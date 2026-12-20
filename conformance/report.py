"""The report: for each engine, how its cases came out, by area."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from .run import Verdict

RESULTS = ("same", "listed", "not built", "no reference", "fail")


def render(
    verdicts: Sequence[Verdict], versions: dict[str, str], reference: str
) -> str:
    lines = ["# Conformance", ""]
    lines += [f"- {name} {version}" for name, version in versions.items()]
    lines += [f"- Reference: {reference}", ""]
    engines = list(dict.fromkeys(v.engine for v in verdicts))
    for engine in engines:
        mine = [v for v in verdicts if v.engine == engine]
        lines += [f"## {engine}", ""]
        lines.append(
            "| Area | Cases | " + " | ".join(r.capitalize() for r in RESULTS) + " |"
        )
        lines.append("|---|---|" + "---|" * len(RESULTS))
        areas = list(dict.fromkeys(v.area for v in mine))
        for area in [*areas, None]:
            rows = mine if area is None else [v for v in mine if v.area == area]
            tally = Counter(v.result for v in rows)
            cells = " | ".join(str(tally[r]) if tally[r] else "" for r in RESULTS)
            lines.append(f"| {area or '**All**'} | {len(rows)} | {cells} |")
        lines.append("")
        missing = Counter(v.detail for v in mine if v.result == "not built")
        if missing:
            parts = ", ".join(f"`{f}` ({n})" for f, n in sorted(missing.items()))
            lines += [f"Not built, by the feature a case needs: {parts}.", ""]
        listed = Counter(v.detail for v in mine if v.result == "listed")
        if listed:
            parts = ", ".join(f"`{d}` ({n})" for d, n in sorted(listed.items()))
            lines += [f"Listed differences shown: {parts}.", ""]
    fails = [v for v in verdicts if v.result == "fail"]
    if fails:
        lines += ["## Failures", ""]
        lines += [f"- **{v.engine}**, `{v.case}`: {v.detail}" for v in fails]
        lines.append("")
    return "\n".join(lines)
