"""What a run measured, as JSON with every run kept, and as Markdown tables.

The header says what the numbers depend on: the machine, whether it was on
battery, how busy it was, each engine's version, client and durability, and the
commit of bidbms and this benchmark, so a number can be traced to exactly what
produced it.
"""

import json
import os
import platform
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from .ops import OPS
from .runner import LOADS, Outcome, Plan

REPO = Path(__file__).resolve().parent.parent
LABELS = {
    "load": "Load every row (bulk path, into an empty table)",
    **{op.name: op.label for op in OPS},
    "round_trip": "Round trip: SELECT 1",
}
CHECKS = {
    "check_loaded": "the table after loading",
    "check_after": "the table after the writes",
}


def _run(*args: str) -> str:
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _cpu() -> str:
    if platform.system() == "Darwin":
        return _run("sysctl", "-n", "machdep.cpu.brand_string")
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return platform.processor()


def _memory_gb() -> float:
    if platform.system() == "Darwin":
        return round(int(_run("sysctl", "-n", "hw.memsize") or 0) / 2**30, 1)
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal"):
            return round(int(line.split()[1]) / 2**20, 1)
    return 0.0


def _power() -> str:
    """On a Mac, AC or battery, since a laptop on battery can run slower."""
    first = _run("pmset", "-g", "batt").splitlines()[:1]
    return first[0].split("'")[1] if first and "'" in first[0] else ""


def environment(plan: Plan) -> dict[str, object]:
    changed = _run(
        "git", "-C", str(REPO), "status", "--porcelain", "--", "bidbms", "bench"
    )
    return {
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cpu": _cpu(),
        "cores": os.cpu_count(),
        "memory_gb": _memory_gb(),
        "os": platform.platform(),
        "power": _power(),
        "load_average_start": round(os.getloadavg()[0], 2),
        "python": platform.python_version(),
        "bidbms_commit": _run("git", "-C", str(REPO), "rev-parse", "--short", "HEAD"),
        "uncommitted_changes": bool(changed),
        "tables_written_under": str(
            plan.folder or Path(os.environ.get("TMPDIR", "/tmp"))
        ),
        "durability": plan.durability,
        "sizes": plan.sizes,
        "min_runs": plan.min_runs,
        "max_runs": plan.max_runs,
        "budget_s": plan.budget_s,
    }


def busy(env: dict[str, object]) -> str:
    """A warning when other work was running, which makes numbers slow and noisy."""
    keys = ("load_average_start", "load_average_end", "load_average_max")
    worst = max(env[k] for k in keys if env.get(k) is not None)
    if worst > max(2.0, (env["cores"] or 4) / 4):
        return (
            f"The machine was busy (load average up to {worst} on {env['cores']} "
            "cores): other work shared it, so these numbers run slow and noisy. "
            "Close other work and run again for numbers to publish."
        )
    return ""


def as_json(env: dict[str, object], outcome: Outcome) -> dict[str, object]:
    env["load_average_end"] = round(os.getloadavg()[0], 2)
    env["load_average_max"] = max(
        [env["load_average_start"], env["load_average_end"], *outcome.load_averages]
    )
    return {
        "environment": env,
        "engines": outcome.settings,
        "results": [r.as_dict() for r in outcome.results],
    }


def save(data: dict[str, object], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def human(ns: float) -> str:
    """Three significant figures in the unit that fits: 812 ns, 3.41 ms, 1.20 s."""
    for unit, scale in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if ns >= scale:
            value = ns / scale
            return f"{value:.3g} {unit}" if value < 100 else f"{value:.0f} {unit}"
    return f"{ns:.0f} ns"


def spread(runs_ns: list[int]) -> float:
    """The middle half of the runs' width, as a share of the median."""
    runs = sorted(runs_ns)
    if len(runs) < 5:
        return 0.0
    q1, q3 = runs[len(runs) // 4], runs[(3 * len(runs)) // 4]
    return (q3 - q1) / runs[len(runs) // 2]


def _cell(result: dict[str, object] | None) -> str:
    if result is None:
        return "–"
    if result["error"]:
        return "**wrong**"
    return human(result["median_ns"])


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    return [
        "| " + " | ".join(head) + " |",
        "|---|" + "---:|" * (len(head) - 1),
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _header(env: dict[str, object], engines: dict[str, dict[str, str]]) -> list[str]:
    sync = (
        "no engine calls fsync on a write"
        if env["durability"] == "matched"
        else "SQLite and PostgreSQL call fsync as they ship; bidbms never does"
    )
    dirty = " with uncommitted changes" if env["uncommitted_changes"] else ""
    power = f", on {env['power']}" if env["power"] else ""
    lines = [
        "# bidbms benchmark",
        "",
        f"Ran {env['ran_at']} on {env['cpu']} ({env['cores']} cores), "
        f"{env['memory_gb']} GB, {env['os']}{power}; load average "
        f"{env['load_average_start']} at the start, {env['load_average_end']} "
        f"at the end and up to {env['load_average_max']} in between. "
        f"Python {env['python']}, bidbms and this benchmark at "
        f"`{env['bidbms_commit']}`{dirty}. Durability {env['durability']}: {sync}.",
    ]
    if warning := busy(env):
        lines += ["", f"**{warning}**"]
    lines += [
        "",
        "| Engine | Version | Called through | Durability | Storage |",
        "|---|---|---|---|---|",
    ]
    for s in engines.values():
        version = s.get("version", f"`{env['bidbms_commit']}`")
        lines.append(
            f"| {s['label']} | {version} | {s['client']} | {s['durability']} "
            f"| {s['storage']} |"
        )
    notes = [s["note"] for s in engines.values() if s.get("note")]
    lines += [line for note in notes for line in ("", f"**{note}**")]
    return lines


def markdown(data: dict[str, object]) -> str:
    env: dict[str, object] = data["environment"]
    engines: dict[str, dict[str, str]] = data["engines"]
    results: list[dict[str, object]] = data["results"]
    names = list(engines)
    labels = [engines[n]["label"] for n in names]
    by = {(r["size"], r["engine"], r["op"]): r for r in results}
    ops = [op for op in LABELS if any(r["op"] == op for r in results)]
    sizes: list[int] = env["sizes"]
    lines = _header(env, engines)
    for size in sizes:
        rows = [
            [LABELS[op], *(_cell(by.get((size, n, op))) for n in names)] for op in ops
        ]
        lines += ["", f"## {size:,} rows", "", *_table(["Operation", *labels], rows)]
    lines += [
        "",
        f"Each cell is the median of {env['min_runs']} to {env['max_runs']} runs, "
        f"as many as fit in {env['budget_s']} s (load: {LOADS} runs), and every "
        "run's answer was checked. The JSON keeps every run.",
    ]
    if len(sizes) > 1:
        lines += ["", "## How time grows with rows"]
        for name in names:
            rows = [
                [LABELS[op], *(_cell(by.get((s, name, op))) for s in sizes)]
                for op in ops
                if any(by.get((s, name, op)) for s in sizes)
            ]
            head = ["Operation", *(f"{s:,} rows" for s in sizes)]
            lines += ["", f"### {engines[name]['label']}", "", *_table(head, rows)]
    noisy = sorted(
        (r for r in results if not r["error"] and spread(r["runs_ns"]) > 0.25),
        key=lambda r: -spread(r["runs_ns"]),
    )
    if noisy:
        lines += [
            "",
            "## Noisiest numbers",
            "",
            "The middle half of their runs spread wider than a quarter of the "
            "median, so treat them as rough:",
            "",
        ]
        lines += [
            f"- {engines[r['engine']]['label']}, {r['size']:,} rows, "
            f"{LABELS[r['op']]}: median {human(r['median_ns'])}, middle half spread "
            f"{spread(r['runs_ns']):.0%} of it"
            for r in noisy
        ]
    wrong = [r for r in results if r["error"]]
    if wrong:
        lines += [
            "",
            "## Wrong answers",
            "",
            "These numbers are left out, since the engine's answer was wrong:",
            "",
        ]
        lines += [
            f"- {engines[r['engine']]['label']}, {r['size']:,} rows, "
            f"{LABELS.get(r['op']) or CHECKS.get(r['op'], r['op'])}: {r['error']}"
            for r in wrong
        ]
    return "\n".join(lines) + "\n"
