"""Load each engine, time every operation on it, and check every answer.

Fairness, in the order it happens for each table size:

1. Every engine loads the same rows through its own bulk path, LOADS times,
   each into a new, empty table; the last one stays for the operations.
2. After each load, untimed housekeeping (PostgreSQL's VACUUM ANALYZE and
   CHECKPOINT), then os.sync(), so no engine's writes from loading are still
   going to disk while another engine is being timed.
3. Every engine's whole table is checked against the rows before anything is
   timed, and again after the writes, which were each undone.
4. Each engine does an operation's runs back to back, after one untimed
   warm-up run that also tells how long a run takes. Runs of different engines
   aren't interleaved: a 10 ms bidbms scan between two lookups left the CPU's
   caches cold and PostgreSQL's process asleep, which made SQLite's lookup
   take 57 µs instead of about 10, and PostgreSQL's 650 µs instead of 370.
   Instead the engines' order rotates from one load or operation to the next,
   so a laptop slowly warming up and slowing down is shared by every engine
   rather than landing on the last one.
5. An engine runs an operation until it has spent the time budget, at least
   min_runs and at most max_runs times, so a 2 µs lookup gets enough runs for a
   steady median and a 2 s rewrite doesn't take all day.
6. Garbage is collected once before each operation's warm-up, never between
   timed runs: collecting walks every Python object and leaves the CPU's
   caches cold, which made a 4.7 µs SQLite lookup take 10 to 45 µs.
   Python's own collection stays on during runs, as it is in an app.
"""

import gc
import itertools
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .dataset import Answers, fingerprint, rows
from .engines import Engine
from .ops import OPS, Op, Wrong

ROUND_TRIPS = 200
LOADS = 3


@dataclass
class Plan:
    engines: list[Engine]
    sizes: list[int]
    ops: tuple[Op, ...] = OPS
    durability: str = "matched"
    min_runs: int = 5
    max_runs: int = 1000
    budget_s: float = 1.0
    folder: Path | None = None
    progress: Callable[[str], None] = lambda message: None


@dataclass
class Result:
    size: int
    engine: str
    op: str
    runs_ns: list[int] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        runs = sorted(self.runs_ns)
        return {
            "size": self.size,
            "engine": self.engine,
            "op": self.op,
            "runs": len(runs),
            "median_ns": _median(runs) if runs else None,
            "min_ns": runs[0] if runs else None,
            "max_ns": runs[-1] if runs else None,
            "runs_ns": self.runs_ns,
            "error": self.error,
        }


def _median(runs: list[int]) -> int:
    mid = len(runs) // 2
    return runs[mid] if len(runs) % 2 else (runs[mid - 1] + runs[mid]) // 2


def _rotated(engines: list[Engine], turn: int) -> list[Engine]:
    if not engines:
        return []
    turn %= len(engines)
    return engines[turn:] + engines[:turn]


def _why(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, Wrong) else f"{type(exc).__name__}: {exc}"


def _timed_run(op: Op, engine: Engine, answers: Answers, k: int) -> int:
    args = op.args(answers, k)
    start = time.perf_counter_ns()
    out = op.run(engine, args)
    elapsed = time.perf_counter_ns() - start
    op.check(engine, answers, k, out)
    if op.undo is not None:
        op.undo(engine, answers, k)
    return elapsed


def _check_table(engine: Engine, answers: Answers, when: str) -> None:
    got = fingerprint(engine.tuples(engine.read_all()))
    if got != answers.every_row:
        raise Wrong(f"{when}, (rows, checksum) was {got}, expected {answers.every_row}")


def _load(
    plan: Plan,
    size: int,
    folder: Path,
    turns: Iterator[int],
    opened: list[Engine],
    out: list[Result],
    settings: dict[str, dict[str, str]],
) -> None:
    data = rows(size)
    results = {e.name: Result(size, e.name, "load") for e in plan.engines}
    for n in range(LOADS):
        for engine in _rotated(plan.engines, next(turns)):
            engine.open(folder / f"{engine.name}-{n}", plan.durability)
            opened.append(engine)
            settings.setdefault(
                engine.name, {"label": engine.label, **engine.settings()}
            )
            prepared = engine.prepare(data)
            gc.collect()
            start = time.perf_counter_ns()
            engine.load(prepared)
            results[engine.name].runs_ns.append(time.perf_counter_ns() - start)
            del prepared
            engine.settle()
            os.sync()
            if n < LOADS - 1:
                opened.remove(engine)
                engine.close()
    out.extend(results.values())


def _round_trips(live: list[Engine], size: int, out: list[Result]) -> None:
    for engine in live:
        if type(engine).round_trip is Engine.round_trip:
            continue
        result = Result(size, engine.name, "round_trip")
        for _ in range(ROUND_TRIPS):
            start = time.perf_counter_ns()
            engine.round_trip()
            result.runs_ns.append(time.perf_counter_ns() - start)
        out.append(result)


def _measure(
    plan: Plan, op: Op, live: list[Engine], answers: Answers, turn: int
) -> list[Result]:
    results = []
    budget_ns = plan.budget_s * 1e9
    for engine in _rotated(live, turn):
        result = Result(answers.size, engine.name, op.name)
        results.append(result)
        gc.collect()
        try:
            warm = _timed_run(op, engine, answers, 0)
        except Exception as exc:
            result.error = f"warm-up: {_why(exc)}"
            continue
        wanted = min(plan.max_runs, max(plan.min_runs, math.ceil(budget_ns / warm)))
        for k in range(1, wanted + 1):
            try:
                result.runs_ns.append(_timed_run(op, engine, answers, k))
            except Exception as exc:
                result.error = f"run {k}: {_why(exc)}"
                break
    return sorted(results, key=lambda r: r.engine)


@dataclass
class Outcome:
    results: list[Result] = field(default_factory=list)
    # each engine's version and settings, as it reported them
    settings: dict[str, dict[str, str]] = field(default_factory=dict)
    # the one-minute load average as each operation started
    load_averages: list[float] = field(default_factory=list)

    @property
    def failed(self) -> list[Result]:
        return [r for r in self.results if r.error]


def _one_size(
    plan: Plan, size: int, folder: Path, turns: Iterator[int], outcome: Outcome
) -> None:
    answers = Answers.of(size)
    out = outcome.results
    opened: list[Engine] = []
    try:
        plan.progress(f"{size:,} rows: loading")
        _load(plan, size, folder, turns, opened, out, outcome.settings)
        live = list(opened)
        for engine in opened:
            try:
                _check_table(engine, answers, "after loading")
            except Exception as exc:
                out.append(Result(size, engine.name, "check_loaded", error=_why(exc)))
                live.remove(engine)
        _round_trips(live, size, out)
        for op in plan.ops:
            plan.progress(f"{size:,} rows: {op.label}")
            outcome.load_averages.append(round(os.getloadavg()[0], 2))
            out.extend(_measure(plan, op, live, answers, next(turns)))
        for engine in live:
            try:
                _check_table(engine, answers, "after every write and its undo")
            except Exception as exc:
                out.append(Result(size, engine.name, "check_after", error=_why(exc)))
    finally:
        for engine in opened:
            engine.close()


def run(plan: Plan) -> Outcome:
    """Every engine, every size, every operation; answers checked throughout."""
    outcome = Outcome()
    turns = itertools.count()
    for size in plan.sizes:
        with tempfile.TemporaryDirectory(
            prefix="bidbms-bench-", dir=plan.folder
        ) as tmp:
            _one_size(plan, size, Path(tmp), turns, outcome)
    return outcome
