"""The shapes the suite is made of: a table, a step, a case and an outcome.

A case is data, so it can exist before an engine can run it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar

Value = int | str | bool | float | Decimal | date | datetime | None
# column, operator, and a value: a tuple for in and not in, a Col, or a Read
Condition = tuple[str, str, Any]
Order = tuple[str, str, str]  # column, "asc" or "desc", NULLs "first" or "last"

PYTHON_TYPES: dict[str, type] = {
    "int": int,
    "text": str,
    "bool": bool,
    "float": float,
    "decimal": Decimal,
    "date": date,
    "instant": datetime,
}
OPERATORS = {
    "=": "where",
    "!=": "where",
    "<": "where",
    "<=": "where",
    ">": "where",
    ">=": "where",
    "in": "where.in",
    "not in": "where.in",
    "like": "where.like",
    "ilike": "where.like",
    "contains": "where.contains",
    "icontains": "where.contains",
    "is": "null",
    "is not": "null",
    "is distinct from": "where.distinct",
    "is not distinct from": "where.distinct",
}
SET_OPERATORS = ("in", "not in")


@dataclass(frozen=True)
class Col:
    """Another column of the same row, as what a filter compares with."""

    name: str


@dataclass(frozen=True)
class Group:
    """Filters of which any one, or every one, must match."""

    kind: str  # any_of or all_of
    filters: tuple[Filter, ...]


Filter = Condition | Group


def conditions_in(filters: Sequence[Filter]) -> Iterator[Condition]:
    """Every condition in the filters, those inside groups too."""
    for item in filters:
        if isinstance(item, Group):
            yield from conditions_in(item.filters)
        else:
            yield item


def encode(value: Value, type_name: str) -> Any:
    """A value as JSON holds it."""
    if value is None:
        return None
    if type_name == "decimal":
        return str(value)
    if type_name == "date":
        return value.isoformat()
    if type_name == "instant":
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return value


def decode(raw: Any, type_name: str) -> Value:
    """A value read back from JSON, as its type's Python value."""
    if raw is None:
        return None
    if type_name == "decimal":
        return Decimal(raw)
    if type_name == "date":
        return date.fromisoformat(raw)
    if type_name == "instant":
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if type_name == "float" and type(raw) is int:
        return float(raw)
    if type(raw) is not PYTHON_TYPES[type_name]:
        raise ValueError(f"{raw!r} is not a value of type {type_name}")
    return raw


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool = False


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()
    # column, the table it points to, and that table's primary key column
    foreign_keys: tuple[tuple[str, str, str], ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def type_of(self, column: str) -> str:
        for c in self.columns:
            if c.name == column:
                return c.type
        raise ValueError(f"Table {self.name} has no column {column}")

    def to_json(self) -> dict[str, Any]:
        columns = []
        for c in self.columns:
            col: dict[str, Any] = {"name": c.name, "type": c.type}
            if c.nullable:
                col["nullable"] = True
            columns.append(col)
        out: dict[str, Any] = {
            "name": self.name,
            "primary_key": list(self.primary_key),
            "columns": columns,
        }
        if self.unique:
            out["unique"] = [list(u) for u in self.unique]
        if self.foreign_keys:
            out["foreign_keys"] = {c: [t, k] for c, t, k in self.foreign_keys}
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> Table:
        columns = tuple(
            Column(c["name"], c["type"], bool(c.get("nullable", False)))
            for c in raw["columns"]
        )
        for c in columns:
            if c.type not in PYTHON_TYPES:
                raise ValueError(f"{raw['name']}.{c.name}: unknown type {c.type}")
        return cls(
            raw["name"],
            columns,
            tuple(raw["primary_key"]),
            tuple(tuple(u) for u in raw.get("unique", ())),
            tuple((c, t, k) for c, (t, k) in raw.get("foreign_keys", {}).items()),
        )


Tables = Mapping[str, Table]


def check_foreign_keys(tables: tuple[Table, ...]) -> None:
    """A foreign key points at the primary key of a table listed before it.

    Listed before, so that tables are made and loaded parents first.
    """
    seen: dict[str, Table] = {}
    for table in tables:
        for column, parent, key in table.foreign_keys:
            where = f"{table.name}.{column}"
            if parent not in seen:
                raise ValueError(f"{where} points at {parent}, not listed before it")
            if seen[parent].primary_key != (key,):
                raise ValueError(f"{where} must point at {parent}'s primary key")
            if table.type_of(column) != seen[parent].type_of(key):
                raise ValueError(f"{where} and {parent}.{key} differ in type")
        seen[table.name] = table


def type_of(tables: Tables, table: str, column: str) -> str:
    """A column's type, by its bare name or as table.column."""
    if "." in column:
        table, column = column.split(".", 1)
    return tables[table].type_of(column)


def _kind_of(tables: Tables, table: str) -> Callable[[str], str]:
    """How a filter on a table's rows finds a column's type: by its bare
    name, or as table.column in a join."""
    return lambda column: type_of(tables, table, column)


def _value_json(tables: Tables, kind: str, value: Any) -> Any:
    """What a filter compares with, as JSON: a decimal beside an int column is
    text, and an int beside a decimal one is a number."""
    if isinstance(value, Read):
        return {"query": value.body(tables)}
    if isinstance(value, Col):
        return {"col": value.name}
    if isinstance(value, tuple):
        return [_value_json(tables, kind, each) for each in value]
    if type(value) is int and kind == "decimal":
        return value
    return encode(value, "decimal" if isinstance(value, Decimal) else kind)


def _value_from(tables: Tables, kind: str, raw: Any) -> Any:
    if isinstance(raw, dict):
        return Col(raw["col"]) if "col" in raw else Read.read(raw["query"], tables)
    if isinstance(raw, list):
        return tuple(_value_from(tables, kind, each) for each in raw)
    if type(raw) is int and kind == "decimal":
        return raw
    return decode(raw, "decimal" if isinstance(raw, str) and kind == "int" else kind)


def _filters_json(
    tables: Tables, kind_of: Callable[[str], str], filters: tuple[Filter, ...]
) -> list:
    """Filters as JSON, each value written by its column's type."""
    out: list[Any] = []
    for item in filters:
        if isinstance(item, Group):
            out.append({item.kind: _filters_json(tables, kind_of, item.filters)})
            continue
        column, op, value = item
        out.append([column, op, _value_json(tables, kind_of(column), value)])
    return out


def _filters_from(
    tables: Tables, kind_of: Callable[[str], str], raw: list
) -> tuple[Filter, ...]:
    """Filters read from JSON, each value read by its column's type."""
    out: list[Filter] = []
    for item in raw:
        if isinstance(item, dict):
            ((group, members),) = item.items()
            if group not in ("any_of", "all_of"):
                raise ValueError(f"Unknown group {group!r}")
            out.append(Group(group, _filters_from(tables, kind_of, members)))
            continue
        column, op, value = item
        if op not in OPERATORS:
            raise ValueError(f"Unknown operator {op!r}")
        if op in ("is", "is not") and value is not None:
            raise ValueError(f"{op!r} takes only null")
        out.append((column, op, _value_from(tables, kind_of(column), value)))
    return tuple(out)


def _where_json(tables: Tables, table: str, filters: tuple[Filter, ...]) -> list:
    return _filters_json(tables, _kind_of(tables, table), filters)


def _where_from(tables: Tables, table: str, raw: Mapping[str, Any]) -> tuple:
    return _filters_from(tables, _kind_of(tables, table), raw.get("where", []))


def _filter_needs(filters: tuple[Filter, ...]) -> set[str]:
    needs: set[str] = set()
    if any(isinstance(item, Group) for item in filters):
        needs.add("where.any_of")
    for _, op, value in conditions_in(filters):
        needs.add(OPERATORS[op])
        if isinstance(value, Read):
            needs |= {"where.subquery"} | value.needs()
            continue
        if isinstance(value, Col):
            needs.add("where.col")
            continue
        values = value if op in SET_OPERATORS else (value,)
        if any(isinstance(v, Decimal) for v in values):
            needs.add("type.decimal")
        if any(v is None for v in values):
            needs.add("null")
    return needs


def _values_json(tables: Tables, table: str, values: Mapping[str, Value]) -> dict:
    return {c: encode(v, type_of(tables, table, c)) for c, v in values.items()}


def _values_from(tables: Tables, table: str, raw: Mapping[str, Any]) -> dict:
    return {c: decode(v, type_of(tables, table, c)) for c, v in raw.items()}


class Step:
    """One thing asked of an engine. A new kind of step is a new subclass."""

    kind: ClassVar[str]
    writes: ClassVar[bool] = False
    kinds: ClassVar[dict[str, type[Step]]] = {}
    table: str

    def __init_subclass__(cls) -> None:
        Step.kinds[cls.kind] = cls

    def needs(self) -> set[str]:
        raise NotImplementedError

    def body(self, tables: Tables) -> dict[str, Any]:
        raise NotImplementedError

    def to_json(self, tables: Tables) -> dict[str, Any]:
        return {self.kind: self.body(tables)}

    @staticmethod
    def from_json(raw: Mapping[str, Any], tables: Tables) -> Step:
        ((kind, body),) = raw.items()
        if kind not in Step.kinds:
            raise ValueError(f"Unknown kind of step: {kind}")
        return Step.kinds[kind].read(body, tables)


@dataclass(frozen=True)
class Insert(Step):
    kind: ClassVar[str] = "insert"
    writes: ClassVar[bool] = True
    table: str
    values: Mapping[str, Value]

    def needs(self) -> set[str]:
        return {"insert"} | ({"null"} if None in self.values.values() else set())

    def body(self, tables: Tables) -> dict[str, Any]:
        values = _values_json(tables, self.table, self.values)
        return {"table": self.table, "values": values}

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Insert:
        return cls(raw["table"], _values_from(tables, raw["table"], raw["values"]))


@dataclass(frozen=True)
class InsertMany(Step):
    """Several rows in one call: all of them are written, or none is."""

    kind: ClassVar[str] = "insert_many"
    writes: ClassVar[bool] = True
    table: str
    rows: tuple[Mapping[str, Value], ...]

    def needs(self) -> set[str]:
        nulls = any(None in row.values() for row in self.rows)
        return {"insert_many"} | ({"null"} if nulls else set())

    def body(self, tables: Tables) -> dict[str, Any]:
        rows = [_values_json(tables, self.table, row) for row in self.rows]
        return {"table": self.table, "rows": rows}

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> InsertMany:
        table = raw["table"]
        return cls(table, tuple(_values_from(tables, table, r) for r in raw["rows"]))


@dataclass(frozen=True)
class Update(Step):
    """Set values on the rows the filters match; with no filter, on every row."""

    kind: ClassVar[str] = "update"
    writes: ClassVar[bool] = True
    table: str
    values: Mapping[str, Value]
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        nulls = {"null"} if None in self.values.values() else set()
        return {"update"} | nulls | _filter_needs(self.where)

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {
            "table": self.table,
            "values": _values_json(tables, self.table, self.values),
        }
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Update:
        table = raw["table"]
        return cls(
            table,
            _values_from(tables, table, raw["values"]),
            _where_from(tables, table, raw),
        )


@dataclass(frozen=True)
class Delete(Step):
    """Delete the rows the filters match; with no filter, every row."""

    kind: ClassVar[str] = "delete"
    writes: ClassVar[bool] = True
    table: str
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        return {"delete"} | _filter_needs(self.where)

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Delete:
        table = raw["table"]
        return cls(table, _where_from(tables, table, raw))


JOIN_KINDS = ("inner", "left", "full")
AGG_FUNCS = ("count", "count_distinct", "sum", "avg", "min", "max")


@dataclass(frozen=True)
class Aggregate:
    """One named aggregate expression in a read step."""

    alias: str
    func: str
    column: str

    def output_type(self, tables: Tables, table: str) -> str:
        """Counts are int. SUM and AVG are float for a float column and
        decimal for an int or decimal one, as PostgreSQL answers numeric for
        bigint and numeric. MIN and MAX keep the column's type."""
        if self.func in ("count", "count_distinct"):
            return "int"
        kind = type_of(tables, table, self.column)
        if self.func in ("sum", "avg") and kind != "float":
            return "decimal"
        return kind

    def to_json(self) -> list[str]:
        return [self.func, self.column]

    @classmethod
    def from_json(cls, alias: str, raw: Sequence[str]) -> Aggregate:
        func, column = raw
        if func not in AGG_FUNCS:
            raise ValueError(f"Unknown aggregate function: {func}")
        return cls(alias, func, column)


@dataclass(frozen=True)
class Join:
    """One more table in a read, matched where two columns are equal."""

    table: str
    on: tuple[str, str]
    kind: str = "inner"

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table, "on": list(self.on)}
        if self.kind != "inner":
            out["kind"] = self.kind
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> Join:
        kind = raw.get("kind", "inner")
        if kind not in JOIN_KINDS:
            raise ValueError(f"Unknown kind of join: {kind}")
        left, right = raw["on"]
        return cls(raw["table"], (left, right), kind)


@dataclass(frozen=True)
class Read(Step):
    """Rows of a table, or of tables joined, as the API's query reads them.

    In a join, columns are named table.column. A read in named is a table here."""

    kind: ClassVar[str] = "read"
    table: str
    select: tuple[str, ...] = ("*",)
    where: tuple[Filter, ...] = ()
    order_by: tuple[Order, ...] = ()
    limit: int | None = None
    offset: int | None = None
    joins: tuple[Join, ...] = ()
    group_by: tuple[str, ...] = ()
    aggregates: tuple[Aggregate, ...] = ()
    having: tuple[Filter, ...] = ()
    named: tuple[tuple[str, Read], ...] = ()

    def scope(self, tables: Tables) -> Tables:
        """The tables it can read: the case's, and its own named reads."""
        named = {name: read.as_table(name, tables) for name, read in self.named}
        return {**tables, **named}

    def as_table(self, name: str, tables: Tables) -> Table:
        """The table its answer is to a read that names it. A column drops its
        own table's name, as in SQL, and every column together is the key."""
        names = (c.rpartition(".")[2] for c in self.columns(tables))
        types = self.column_types(tables)
        columns = tuple(Column(c, t) for c, t in zip(names, types, strict=True))
        return Table(name, columns, tuple(c.name for c in columns))

    def needs(self) -> set[str]:
        needs = {"read"} | _filter_needs(self.where) | _filter_needs(self.having)
        for _, read in self.named:
            needs |= {"read.from_query"} | read.needs()
        if self.order_by:
            needs.add("order_by")
        if any(nulls != "last" for _, _, nulls in self.order_by):
            needs.add("order_by.nulls")
        if self.limit is not None or self.offset is not None:
            needs.add("limit")
        if self.joins:
            needs.add("join")
        if any(j.kind == "left" for j in self.joins):
            # a row with no match answers with NULLs
            needs.update(("join.left", "null"))
        if any(j.kind == "full" for j in self.joins):
            needs.update(("join.full", "null"))
        if self.group_by:
            needs.add("group_by")
        if self.aggregates:
            needs.add("aggregate")
        if self.having:
            needs.add("having")
        return needs

    def post_types(self, tables: Tables) -> dict[str, str]:
        """Output column types available after group_by/aggregate."""
        tables = self.scope(tables)
        if not (self.group_by or self.aggregates):
            if not self.joins:
                return {c.name: c.type for c in tables[self.table].columns}
            joined = (self.table, *(j.table for j in self.joins))
            return {f"{t}.{c.name}": c.type for t in joined for c in tables[t].columns}
        out = {c: type_of(tables, self.table, c) for c in self.group_by}
        for agg in self.aggregates:
            out[agg.alias] = agg.output_type(tables, self.table)
        return out

    def columns(self, tables: Tables) -> tuple[str, ...]:
        """The columns it answers with, a bare * spelled out."""
        tables = self.scope(tables)
        if self.select != ("*",):
            return self.select
        if self.group_by or self.aggregates:
            return (*self.group_by, *(a.alias for a in self.aggregates))
        if not self.joins:
            return tables[self.table].names
        joined = (self.table, *(j.table for j in self.joins))
        return tuple(f"{t}.{c}" for t in joined for c in tables[t].names)

    def column_types(self, tables: Tables) -> tuple[str, ...]:
        """The type of each column in columns(tables)."""
        types_map = self.post_types(tables)
        return tuple(types_map[c] for c in self.columns(tables))

    def unique_order(self, tables: Tables) -> bool:
        """Whether its order leaves no two rows tied, so the answer is one list."""
        tables = self.scope(tables)
        if self.group_by:
            ordered = {c for c, _, _ in self.order_by}
            return all(c in ordered for c in self.group_by)
        if self.aggregates:
            return True
        ordered = {c if "." in c else f"{self.table}.{c}" for c, _, _ in self.order_by}
        joined = (self.table, *(j.table for j in self.joins))
        return all(f"{t}.{c}" in ordered for t in joined for c in tables[t].primary_key)

    def check(self, tables: Tables) -> None:
        paged = self.limit is not None or self.offset is not None
        if paged and not self.unique_order(tables):
            raise ValueError(
                "A read with limit or offset must order by the primary key last, "
                "so that ties cannot change which rows it answers with"
            )

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.named:
            out["with"] = {name: read.body(tables) for name, read in self.named}
            tables = self.scope(tables)
        if self.joins:
            out["joins"] = [j.to_json() for j in self.joins]
        if self.select != ("*",):
            out["select"] = list(self.select)
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        if self.group_by:
            out["group_by"] = list(self.group_by)
        if self.aggregates:
            out["aggregate"] = {a.alias: a.to_json() for a in self.aggregates}
        if self.having:
            post_types = self.post_types(tables)
            out["having"] = _filters_json(tables, post_types.__getitem__, self.having)
        if self.order_by:
            out["order_by"] = [list(o) for o in self.order_by]
        if self.limit is not None:
            out["limit"] = self.limit
        if self.offset is not None:
            out["offset"] = self.offset
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Read:
        table = raw["table"]
        named = tuple((n, cls.read(r, tables)) for n, r in raw.get("with", {}).items())
        tables = cls(table, named=named).scope(tables)
        group_by = tuple(raw.get("group_by", ()))
        aggs = tuple(
            Aggregate.from_json(alias, spec)
            for alias, spec in raw.get("aggregate", {}).items()
        )
        joins = tuple(Join.from_json(j) for j in raw.get("joins", ()))
        order = tuple(
            (o[0], o[1] if len(o) > 1 else "asc", o[2] if len(o) > 2 else "last")
            for o in raw.get("order_by", ())
        )
        step = cls(
            table,
            tuple(raw.get("select", ("*",))),
            _where_from(tables, table, raw),
            order,
            raw.get("limit"),
            raw.get("offset"),
            joins,
            group_by,
            aggs,
            named=named,
        )
        # having names the grouped columns, so its values read by their types
        post_types = step.post_types(tables)
        having = _filters_from(tables, post_types.__getitem__, raw.get("having", []))
        step = replace(step, having=having)
        step.check(tables)
        return step


def reads_in(step: Step) -> Iterator[Read]:
    """The read a step is, if it is one, and each read inside its conditions."""
    if isinstance(step, Read):
        yield step
        for _, read in step.named:
            yield from reads_in(read)
    filters = (*getattr(step, "where", ()), *getattr(step, "having", ()))
    for _, _, value in conditions_in(filters):
        if isinstance(value, Read):
            yield from reads_in(value)


@dataclass(frozen=True)
class Count(Step):
    """How many rows the filters match."""

    kind: ClassVar[str] = "count"
    table: str
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        return {"count"} | _filter_needs(self.where)

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Count:
        table = raw["table"]
        return cls(table, _where_from(tables, table, raw))


@dataclass(frozen=True)
class Case:
    """Tables, the rows they start with, and the steps run on them in order."""

    name: str
    tables: tuple[Table, ...]
    rows: Mapping[str, tuple[tuple[Value, ...], ...]]
    steps: tuple[Step, ...]
    about: str = ""
    shows: tuple[str, ...] = ()  # the listed differences it is here to show
    reference: str = "postgresql"
    area: str = ""  # the file it came from, which the report groups by

    @property
    def by_name(self) -> dict[str, Table]:
        return {t.name: t for t in self.tables}

    def needs(self) -> frozenset[str]:
        needs: set[str] = set()
        for table in self.tables:
            needs.update(f"type.{c.type}" for c in table.columns)
            if any(c.nullable for c in table.columns):
                needs.add("null")
            if table.foreign_keys:
                needs.add("foreign_key")
        if any(v is None for rows in self.rows.values() for r in rows for v in r):
            needs.add("null")
        tables = self.by_name
        for step in self.steps:
            needs.update(step.needs())
            for read in reads_in(step):
                # an answer can hold a type no table has: SUM of int is decimal
                needs.update(f"type.{kind}" for kind in read.column_types(tables))
                kinds = read.post_types(tables)
                named = (c for c, _, _ in conditions_in(read.having))
                needs.update(f"type.{kinds[c]}" for c in named)
        return frozenset(needs)

    def to_json(self) -> dict[str, Any]:
        tables = self.by_name
        out: dict[str, Any] = {"name": self.name}
        if self.about:
            out["about"] = self.about
        if self.shows:
            out["shows"] = list(self.shows)
        if self.reference != "postgresql":
            out["reference"] = self.reference
        out["tables"] = [t.to_json() for t in self.tables]
        out["rows"] = {
            name: [
                [
                    encode(v, c.type)
                    for v, c in zip(row, tables[name].columns, strict=True)
                ]
                for row in rows
            ]
            for name, rows in self.rows.items()
        }
        out["steps"] = [s.to_json(tables) for s in self.steps]
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any], area: str = "") -> Case:
        tables = tuple(Table.from_json(t) for t in raw["tables"])
        by_name = {t.name: t for t in tables}
        try:
            check_foreign_keys(tables)
        except ValueError as exc:
            raise ValueError(f"Case {raw['name']}: {exc}") from exc
        rows = {}
        for name, table_rows in raw.get("rows", {}).items():
            columns = by_name[name].columns
            rows[name] = tuple(
                tuple(decode(v, c.type) for v, c in zip(row, columns, strict=True))
                for row in table_rows
            )
        try:
            steps = tuple(Step.from_json(s, by_name) for s in raw["steps"])
        except ValueError as exc:
            raise ValueError(f"Case {raw['name']}: {exc}") from exc
        return cls(
            raw["name"],
            tables,
            rows,
            steps,
            raw.get("about", ""),
            tuple(raw.get("shows", ())),
            raw.get("reference", "postgresql"),
            area,
        )

    def digest(self) -> str:
        """What ties a saved answer to this exact case."""
        body = self.to_json()
        body.pop("about", None)
        text = json.dumps(body, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Rows:
    columns: tuple[str, ...]
    types: tuple[str, ...]
    rows: tuple[tuple[Value, ...], ...]


@dataclass(frozen=True)
class Number:
    """How many rows a write changed, or a count answered."""

    count: int


@dataclass(frozen=True)
class Refused:
    """The engine said no, and why: duplicate_key, foreign_key, and so on."""

    why: str


@dataclass(frozen=True)
class NotBuilt:
    """The engine does not have a feature the case needs."""

    feature: str


@dataclass(frozen=True)
class Crashed:
    """An error no rule expects."""

    error: str


Outcome = Rows | Number | Refused | NotBuilt | Crashed


def outcome_to_json(outcome: Outcome) -> dict[str, Any]:
    match outcome:
        case Rows(columns, types, rows):
            body = {
                "columns": list(columns),
                "types": list(types),
                "rows": [
                    [encode(v, t) for v, t in zip(row, types, strict=True)]
                    for row in rows
                ],
            }
            return {"rows": body}
        case Number(count):
            return {"number": count}
        case Refused(why):
            return {"refused": why}
        case NotBuilt(feature):
            return {"not_built": feature}
        case Crashed(error):
            return {"crashed": error}
    raise TypeError(f"Not an outcome: {outcome!r}")


def outcome_from_json(raw: Mapping[str, Any]) -> Outcome:
    ((kind, body),) = raw.items()
    match kind:
        case "rows":
            types = tuple(body["types"])
            rows = tuple(
                tuple(decode(v, t) for v, t in zip(row, types, strict=True))
                for row in body["rows"]
            )
            return Rows(tuple(body["columns"]), types, rows)
        case "number":
            return Number(body)
        case "refused":
            return Refused(body)
        case "not_built":
            return NotBuilt(body)
        case "crashed":
            return Crashed(body)
    raise ValueError(f"Unknown kind of outcome: {kind}")
