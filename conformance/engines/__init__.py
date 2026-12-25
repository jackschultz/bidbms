"""An engine: one system the cases run on.

A kind of step it has no handler for is answered "not built"."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from ..shapes import Crashed, NotBuilt, Outcome, Refused, Step, Table, Tables, Value


class Unavailable(Exception):
    """The system isn't there to run on: no server, or no driver."""


class Engine:
    name: ClassVar[str]

    def version(self) -> str:
        raise NotImplementedError

    def features(self) -> frozenset[str]:
        raise NotImplementedError

    def start(self, tables: Sequence[Table]) -> None:
        """An empty database holding these tables, and nothing else."""
        raise NotImplementedError

    def load(self, table: Table, rows: Sequence[Sequence[Value]]) -> None:
        """The rows a case starts with. Loading is not a step under test."""
        raise NotImplementedError

    def close(self) -> None:
        pass

    def refusal(self, exc: Exception) -> str | None:
        """Why the system said no, if this error is a refusal."""
        return None

    def run(self, step: Step, tables: Tables) -> Outcome:
        handler = getattr(self, f"do_{step.kind}", None)
        if handler is None:
            return NotBuilt(step.kind)
        try:
            return handler(step, tables)
        except Exception as exc:
            why = self.refusal(exc)
            if why is not None:
                return Refused(why)
            return Crashed(f"{type(exc).__name__}: {exc}")
