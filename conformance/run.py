"""Run cases on engines and judge each answer against its reference.

A case run on an engine has one of five results:

    same          every step answered as the reference did
    listed        it differed only in ways differences.py lists
    not built     the engine lacks a feature the case needs
    no reference  the reference cannot run the case
    fail          anything else
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import differences
from .engines import Engine
from .generate import cut_down, random_case
from .same import how_to_compare, same
from .shapes import (
    Case,
    Count,
    Crashed,
    NotBuilt,
    Outcome,
    Read,
    Refused,
    Step,
    Table,
    outcome_from_json,
    outcome_to_json,
    type_of,
)

HERE = Path(__file__).parent
CASES = HERE / "cases"
EXPECTED = HERE / "expected"


@dataclass(frozen=True)
class Verdict:
    case: str
    area: str
    engine: str
    result: str
    detail: str = ""  # the differences' ids, the missing feature, or what differed


def load_cases(folder: Path = CASES) -> list[Case]:
    """Every case under a folder; a file holds one case or a list of them."""
    cases: list[Case] = []
    for path in sorted(folder.rglob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        # a file's own tables and rows are what each of its cases starts from
        shared = {k: raw[k] for k in ("tables", "rows") if k in raw}
        for one in raw["cases"] if "cases" in raw else [raw]:
            cases.append(Case.from_json({**shared, **one}, area=path.stem))
    names = [c.name for c in cases]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ValueError(f"Two cases share a name: {', '.join(twice)}")
    return cases


def whole_table(table: Table) -> Read:
    """Every row of a table in primary key order, read after each write."""
    return Read(
        table.name, order_by=tuple((c, "asc", "last") for c in table.primary_key)
    )


def plan(case: Case) -> list[tuple[int, Step]]:
    """The steps as they run: each write is followed by a read of its table."""
    tables = case.by_name
    out: list[tuple[int, Step]] = []
    for n, step in enumerate(case.steps, start=1):
        out.append((n, step))
        if step.writes:
            out.append((n, whole_table(tables[step.table])))
    return out


def start(case: Case, engine: Engine) -> None:
    """Make the case's tables and load their rows, a table after every table
    it points at."""
    engine.start(case.tables)
    for table in case.tables:
        engine.load(table, case.rows.get(table.name, ()))


def play(case: Case, engine: Engine) -> list[Outcome]:
    """One engine's outcome for each step in the plan."""
    missing = sorted(case.needs() - engine.features())
    if missing:
        return [NotBuilt(missing[0])]
    tables = case.by_name
    try:
        start(case, engine)
    except Exception as exc:
        return [Crashed(f"could not set up the case: {type(exc).__name__}: {exc}")]
    return [engine.run(step, tables) for _, step in plan(case)]


def judge(
    case: Case,
    engine: str,
    got: Sequence[Outcome],
    reference: str,
    want: Sequence[Outcome],
) -> Verdict:
    def verdict(result: str, detail: str = "") -> Verdict:
        return Verdict(case.name, case.area, engine, result, detail)

    if len(want) == 1 and isinstance(want[0], NotBuilt):
        return verdict("no reference", want[0].feature)
    if len(got) == 1 and isinstance(got[0], NotBuilt):
        return verdict("not built", got[0].feature)
    steps = plan(case)
    if len(got) != len(steps) or len(want) != len(steps):
        return verdict("fail", f"{got[0]!r}, and the reference {want[0]!r}")
    tables = case.by_name
    listed: list[str] = []
    for (n, step), mine, theirs in zip(steps, got, want):
        how, sorted_by = how_to_compare(step, tables)
        differs = same(mine, theirs, how, sorted_by)
        if differs is None:
            continue
        known = differences.find(engine, reference, step, mine, theirs)
        if known is None:
            return verdict("fail", f"step {n} ({step.kind}) {differs}")
        listed.append(known.id)
        if known.parts_ways:
            break
    if listed:
        return verdict("listed", ", ".join(dict.fromkeys(listed)))
    return verdict("same")


def check_printed(case: Case, engine: Engine, sql: Engine) -> Verdict | None:
    """Run the SQL an engine prints for each read on a SQL engine.

    Both hold the same rows, so the printed SQL must answer what the engine
    itself answered. None when the engine prints no SQL or either cannot
    run the case.
    """
    if not hasattr(engine, "printed") or not hasattr(sql, "run_printed"):
        return None
    needs = case.needs()
    if needs - engine.features() or needs - sql.features():
        return None
    name = f"{engine.name} sql()"
    tables = case.by_name
    listed: list[str] = []
    try:
        for one in (engine, sql):
            start(case, one)
    except Exception:
        return None
    for n, step in enumerate(case.steps, start=1):
        mine = engine.run(step, tables)
        theirs = sql.run(step, tables)
        if step.writes:
            if type(mine) is not type(theirs):
                break  # the two now hold different rows
            continue
        if not isinstance(step, Read | Count) or getattr(step, "joins", ()):
            continue
        try:
            text, params = engine.printed(step)
        except Exception as exc:
            if isinstance(mine, Refused):
                continue  # it refuses to print what it refuses to run
            detail = f"step {n} could not be printed: {type(exc).__name__}: {exc}"
            return Verdict(case.name, case.area, name, "fail", detail)
        if isinstance(step, Read):
            columns = step.columns(tables)
            types = tuple(type_of(tables, step.table, c) for c in columns)
        else:
            columns, types = (), ()
        printed = sql.run_printed(text, params, columns, types)
        how, sorted_by = how_to_compare(step, tables)
        differs = same(printed, mine, how, sorted_by)
        if differs is None:
            continue
        known = differences.find(name, sql.name, step, mine, printed)
        if known is None:
            detail = f"step {n}: {text!r} on {sql.name} {differs}"
            return Verdict(case.name, case.area, name, "fail", detail)
        listed.append(known.id)
    if listed:
        detail = ", ".join(dict.fromkeys(listed))
        return Verdict(case.name, case.area, name, "listed", detail)
    return Verdict(case.name, case.area, name, "same")


def save_answers(engine: Engine, cases: Iterable[Case]) -> Path:
    """Save an engine's answers, so a later run needs no live engine."""
    saved = {}
    for case in cases:
        outcomes = play(case, engine)
        saved[case.name] = {
            "digest": case.digest(),
            "outcomes": [outcome_to_json(o) for o in outcomes],
        }
    body = {"engine": engine.name, "version": engine.version(), "cases": saved}
    path = EXPECTED / f"{engine.name}.json"
    path.parent.mkdir(exist_ok=True)
    text = json.dumps(body, indent=1, ensure_ascii=True, sort_keys=True)
    path.write_text(text + "\n", encoding="utf-8")
    return path


def saved_answers(engine: str) -> tuple[str, dict[str, tuple[str, list[Outcome]]]]:
    """An engine's saved version and, by case name, its digest and outcomes."""
    path = EXPECTED / f"{engine}.json"
    if not path.exists():
        return "", {}
    body = json.loads(path.read_text(encoding="utf-8"))
    answers = {
        name: (one["digest"], [outcome_from_json(o) for o in one["outcomes"]])
        for name, one in body["cases"].items()
    }
    return body["version"], answers


def fixed_round(
    cases: Iterable[Case],
    engines: Sequence[Engine],
    reference: str,
    live: Engine | None,
) -> list[Verdict]:
    """Judge every case on every engine, against the reference live or as saved."""
    _, saved = ("", {}) if live is not None else saved_answers(reference)
    verdicts: list[Verdict] = []
    for case in cases:
        if live is not None:
            want = play(case, live)
        else:
            digest, want = saved.get(case.name, ("", []))
            if digest != case.digest():
                stale = "no saved answer for this case as it is now: record again"
                verdicts += [
                    Verdict(case.name, case.area, e.name, "no reference", stale)
                    for e in engines
                ]
                continue
        for engine in engines:
            got = play(case, engine)
            verdicts.append(judge(case, engine.name, got, reference, want))
    return verdicts


def printed_round(
    cases: Iterable[Case], engine: Engine, sqls: Sequence[Engine]
) -> list[Verdict]:
    """Check the SQL an engine prints, on each SQL engine given."""
    found = (check_printed(case, engine, sql) for case in cases for sql in sqls)
    return [v for v in found if v is not None]


def random_round(
    seeds: Iterable[int], engines: Sequence[Engine], reference: Engine
) -> list[Verdict]:
    """Random cases on every engine against a live reference, each failure cut down."""
    features = reference.features()
    for engine in engines:
        features &= engine.features()
    verdicts: list[Verdict] = []
    for seed in seeds:
        case = random_case(seed, features)
        want = play(case, reference)
        for engine in engines:
            verdict = judge(case, engine.name, play(case, engine), reference.name, want)
            if verdict.result == "fail":
                verdict = _cut_down(case, seed, engine, reference)
            verdicts.append(verdict)
            printed = check_printed(case, engine, reference)
            if printed is not None:
                verdicts.append(printed)
    return verdicts


def _cut_down(case: Case, seed: int, engine: Engine, reference: Engine) -> Verdict:
    def judged(one: Case) -> Verdict:
        want = play(one, reference)
        return judge(one, engine.name, play(one, engine), reference.name, want)

    small = cut_down(case, lambda one: judged(one).result == "fail")
    verdict = judged(small)
    text = json.dumps(small.to_json(), ensure_ascii=True)
    detail = (
        f"{verdict.detail}\n  seed {seed}, cut down from {len(case.steps)} steps "
        f"to {len(small.steps)}:\n  {text}"
    )
    return Verdict(case.name, case.area, engine.name, "fail", detail)
