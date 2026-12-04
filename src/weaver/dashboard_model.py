"""The Catalogue Dashboard's model over the catalogues it reads.

The fragment's measures read catalogue tables through table macros, so one set
of measures serves both storage modes. Direct Lake reads one table per
catalogue and relation over OneLake; Import reads one table per relation with
a partition per catalogue.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .errors import CommandError

DIRECT_LAKE = "directLake"
IMPORT = "import"
MODES = (DIRECT_LAKE, IMPORT)
#: Direct Lake reads at most this many catalogues; more require Import.
DIRECT_LAKE_CATALOGUES = 10
#: The longest page measure the Dashboard returns. A DAX text value cannot
#: exceed 2^21 characters.
PAGE_BUDGET = 2_000_000

#: The model table each catalogue relation is read as.
RELATIONS = {
    "Lineage node": "LineageNode",
    "Lineage edge": "LineageEdge",
    "Installation": "Installation",
    "Registry": "Registry",
    "Dependency": "Dependency",
    "Load status": "LoadStatus",
    "Log": "Log",
    "Load statistic": "LoadStatistic",
    "Test status": "TestStatus",
    "Test dictionary": "TestDictionary",
    "Schema dictionary": "SchemaDictionary",
    "Table dictionary": "TableDictionary",
    "Folder dictionary": "FolderDictionary",
    "Column dictionary": "ColumnDictionary",
    "Key dictionary": "KeyDictionary",
    "Foreign key dictionary": "ForeignKeyDictionary",
    "Semantic model": "SemanticModel",
    "Semantic model table": "SemanticModelTable",
    "Semantic model column": "SemanticModelColumn",
    "Semantic model measure": "SemanticModelMeasure",
    "Semantic model relationship": "SemanticModelRelationship",
    "Shortcut": "Shortcut",
    "Mirror": "Mirror",
}
#: Relations a catalogue holds only once something has happened to it: a
#: catalogue that has never been a mirror has no ``_.Mirror``.
OPTIONAL = frozenset({"Mirror"})

#: The table behind the Filters pane: one row per installed object, and per
#: item with none, as deployment read the catalogues.
SCOPE = "Scope"
#: Its fields, in the order they narrow, and the hidden columns that key
#: catalogue rows to them.
SCOPE_FIELDS = ("Workspace", "Item type", "Item name", "Object type", "Object name")
SCOPE_KEYS = ("Catalogue code", "Target", "Schema key", "Object key")
#: The fields that select objects rather than items.
OBJECT_FIELDS = ("Object type", "Object name")
#: Relations whose rows name their item by its physical target, not its name.
TARGET_KEYED = {"Log": ("Target type", "Target name")}


@dataclass(frozen=True)
class DashboardSource:
    """One catalogue the Dashboard reads."""

    #: How the Dashboard names the catalogue: its workspace, or the reference
    #: where one workspace holds two catalogues read.
    label: str
    #: ``Workspace/Warehouse/Name``.
    reference: str
    workspace: str
    workspace_id: str
    warehouse: str
    item_id: str
    #: The Warehouse's SQL endpoint, which Import reads.
    server: str | None = None
    #: Each catalogue table's columns and their SQL types.
    columns: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    #: ``Scope`` rows: workspace, item type, item name, target, object type,
    #: object label, schema name and object name, as deployment read them.
    scope: tuple[tuple[str, ...], ...] = ()

    @property
    def alias(self) -> str:
        """A name part that stays with the catalogue whatever the order given."""

        identity = f"{self.workspace_id}/{self.item_id}".casefold()
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:6]


def declared_columns(table: str) -> dict[str, str]:
    """This Weaver version's columns of a catalogue table, with SQL types."""

    from .catalogue.tables import TABLES_BY_NAME

    declared = TABLES_BY_NAME[table]
    types = {column.public_name: column.warehouse_type for column in declared.columns}
    return {name: types.get(name, "datetime2(6)") for name in declared.public_columns}


def scope_keys(relation: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The columns that key a relation's rows to an item, and to an object.

    Empty when the relation has none, and its rows are not narrowed.
    """

    declared = declared_columns(relation)
    item = TARGET_KEYED.get(relation, ("Item type", "Item name"))
    if not all(name in declared for name in item):
        return (), ()
    objects = ("Schema name", "Object name")
    held = all(name in declared for name in objects)
    return item, (item + objects if held else ())


def template() -> str:
    from .catalogue_dashboard import DASHBOARD
    from .fragments import DASHBOARD as FRAGMENT
    from .fragments import fragment_files

    return fragment_files(FRAGMENT)[f"{DASHBOARD}.tmdl"].decode("utf-8")


_REFERENCE = re.compile(r"'((?:[^']|'')+)'\[([^\]]+)\]")


def required_columns(text: str | None = None) -> dict[str, tuple[str, ...]]:
    """Each catalogue table's columns the measures read, by catalogue table,
    with the columns that key its rows to the Filters pane."""

    text = template() if text is None else text
    found: dict[str, set[str]] = {}
    for table, column in _REFERENCE.findall(text):
        table = table.replace("''", "'")
        if table in RELATIONS:
            found.setdefault(RELATIONS[table], set()).add(column)
    for relation in found:
        item, objects = scope_keys(relation)
        found[relation].update(item, objects)
    return {table: tuple(sorted(columns)) for table, columns in sorted(found.items())}


def missing_columns(source: DashboardSource) -> dict[str, tuple[str, ...]]:
    """What the measures read that ``source`` does not hold, by catalogue table."""

    missing = {}
    for table, columns in required_columns().items():
        if table in OPTIONAL and table not in source.columns:
            continue
        held = {name.casefold() for name in source.columns.get(table, {})}
        absent = tuple(c for c in columns if c.casefold() not in held)
        if absent:
            missing[table] = absent
    return missing


# --- measure macros ---------------------------------------------------------


def _arguments(text: str, start: int) -> tuple[list[str], int]:
    """The top-level arguments of the call whose ``(`` is at ``start``."""

    depth, i, begun, found = 0, start, start + 1, []
    while i < len(text):
        c = text[i]
        if c in "\"'[":
            close = {'"': '"', "'": "'", "[": "]"}[c]
            i += 1
            while i < len(text):
                if text[i] == close:
                    if close != "]" and text[i + 1 : i + 2] == close:
                        i += 2
                        continue
                    break
                i += 1
        elif c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
            if depth == 0:
                found.append(text[begun:i].strip())
                return found, i + 1
        elif c == "," and depth == 1:
            found.append(text[begun:i].strip())
            begun = i + 1
        i += 1
    raise AssertionError(f"unbalanced call at {text[start - 20 : start + 40]!r}")


def _split_top(text: str, separator: str) -> list[str]:
    parts, depth, begun, i = [], 0, 0, 0
    while i < len(text):
        c = text[i]
        if c in "\"'[":
            close = {'"': '"', "'": "'", "[": "]"}[c]
            i += 1
            while i < len(text) and text[i] != close:
                i += 1
        elif c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        elif depth == 0 and text.startswith(separator, i):
            parts.append(text[begun:i].strip())
            begun = i + len(separator)
            i = begun
            continue
        i += 1
    parts.append(text[begun:].strip())
    return parts


def _dax_string(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _one_line(text: str) -> str:
    return " ".join(line.strip() for line in text.splitlines())


class _Expander:
    def __init__(self, sources: Sequence[DashboardSource], mode: str):
        self.sources = tuple(sources)
        self.mode = mode

    def holders(self, table: str) -> list[tuple[int, DashboardSource]]:
        """Each catalogue holding a relation, with its code."""

        relation = RELATIONS[table]
        return [
            (code, source)
            for code, source in enumerate(self.sources, start=1)
            if relation not in OPTIONAL or relation in source.columns
        ]

    def table_name(self, table: str, source: DashboardSource) -> str:
        return table if self.mode == IMPORT else f"{table} {source.alias}"

    def rename(self, text: str, table: str, source: DashboardSource) -> str:
        quoted = "'" + table.replace("'", "''") + "'"
        named = "'" + self.table_name(table, source).replace("'", "''") + "'"
        return text.replace(quoted, named)

    def catalogues(self, arguments: list[str]) -> str:
        head, columns = arguments[0], arguments[1:]
        table_part, _, where = head.partition(" WHERE ")
        table = table_part.strip().strip("'").replace("''", "'")
        if table not in RELATIONS:
            raise AssertionError(f"CATALOGUES reads {table!r}, not a catalogue table")
        filters = _split_top(where, "&&") if where else []
        projected = ", ".join(columns)
        holders = self.holders(table)
        if not holders:
            # No catalogue holds it: the same columns, and no rows.
            blank = ", ".join(f'{name}, ""' for name in columns[0::2])
            return f'FILTER(ROW("@catalogue", "", "@code", "", {blank}), FALSE())'
        if self.mode == IMPORT:
            quoted = "'" + table.replace("'", "''") + "'"
            body = (
                f'SELECTCOLUMNS({quoted}, "@catalogue", {quoted}[Catalogue], '
                f'"@code", {quoted}[Catalogue code], {projected})'
            )
            kept = [*filters, *scope_filters(RELATIONS[table], quoted)]
            return f"CALCULATETABLE({body}, {', '.join(kept)})" if kept else body
        branches = []
        for code, source in holders:
            named = "'" + self.table_name(table, source).replace("'", "''") + "'"
            body = (
                f'SELECTCOLUMNS({named}, "@catalogue", {_dax_string(source.label)}, '
                f'"@code", "{code}", {self.rename(projected, table, source)})'
            )
            kept = [
                *(self.rename(f, table, source) for f in filters),
                *scope_filters(RELATIONS[table], named, code=str(code)),
            ]
            if kept:
                body = f"CALCULATETABLE({body}, {', '.join(kept)})"
            branches.append(body)
        return branches[0] if len(branches) == 1 else f"UNION({', '.join(branches)})"

    def sum_catalogues(self, arguments: list[str]) -> str:
        table = arguments[0].strip().strip("'").replace("''", "'")
        expression = arguments[1]
        holders = self.holders(table)
        if not holders:
            return "0"
        if self.mode == IMPORT:
            return f"({expression})"
        return (
            "("
            + " + ".join(
                f"({self.rename(expression, table, source)})" for _, source in holders
            )
            + ")"
        )

    def expand(self, text: str) -> str:
        macros = {
            "SUM_CATALOGUES(": self.sum_catalogues,
            "CATALOGUES(": self.catalogues,
            "TEST_SUMMARY(": _test_summary,
            "LOAD_SUMMARY(": _load_summary,
        }
        pattern = re.compile(
            r"(?<![A-Z_])(" + "|".join(re.escape(m) for m in macros) + ")"
        )
        while True:
            found = pattern.search(text)
            if not found:
                return text
            start = found.end() - 1
            arguments, end = _arguments(text, start)
            arguments = [self.expand(argument) for argument in arguments]
            text = (
                text[: found.start()] + macros[found.group(1)](arguments) + text[end:]
            )


def scope_filters(relation: str, table: str, *, code: str | None = None) -> list[str]:
    """Filters keeping a relation's rows to what the Filters pane selects.

    Rows are kept by item, and by object while an object field is filtered.
    Without a selection every row is kept, including any added since the
    Dashboard was deployed. The catalogue's own item is always kept: the page
    header names the catalogue from it. ``code`` names the catalogue a Direct Lake table
    holds; an Import table carries it as a column.
    """

    item, objects = scope_keys(relation)
    if not item:
        return []
    scope = f"'{SCOPE}'"
    named = list(item if code is not None else ("Catalogue code", *item))
    from_scope = ["Item type", "Target" if relation in TARGET_KEYED else "Item name"]
    from_scope = from_scope if code is not None else ["Catalogue code", *from_scope]
    rows = f'FILTER({scope}, {scope}[Catalogue code] = "{code}")' if code else scope
    object_filtered = " || ".join(f"ISFILTERED({scope}[{f}])" for f in OBJECT_FIELDS)

    def kept(columns, keys, filtered):
        selected = ", ".join(
            f'"@{i}", {scope}[{key}]' for i, key in enumerate(keys, start=1)
        )
        held = ", ".join(f"{table}[{c}]" for c in columns)
        return (
            f"TREATAS(UNION(SELECTCOLUMNS({rows}, {selected}), "
            f"FILTER(SUMMARIZE({table}, {held}), {filtered})), {held})"
        )

    own = (
        ""
        if relation in TARGET_KEYED
        else f' || {table}[Item type] = "Warehouse" && {table}[Item name] = "_weaver"'
    )
    out = [kept(named, from_scope, f"NOT ISFILTERED({scope}){own}")]
    if objects:
        out.append(
            kept(
                [*named, "Schema name", "Object name"],
                [*from_scope, "Schema key", "Object key"],
                f"NOT ({object_filtered})",
            )
        )
    return out


def _epoch(value: str) -> str:
    return f'IF(ISBLANK({value}), "", FORMAT(({value} - DATE(1970, 1, 1)) * 86400000, "0"))'


def _test_summary(arguments: list[str]) -> str:
    rows, since = arguments
    return (
        f"CONCATENATEX(GROUPBY(FILTER({rows}, [@end] >= {since}), [@code], [@targettype], "
        "[@target], [@schema], [@object], "
        '"@runs", SUMX(CURRENTGROUP(), 1), '
        '"@total", SUMX(CURRENTGROUP(), [@duration]), '
        '"@longest", MAXX(CURRENTGROUP(), [@duration]), '
        '"@failures", SUMX(CURRENTGROUP(), [@failed]), '
        '"@lastend", MAXX(CURRENTGROUP(), [@end])), '
        "_r & [@code] & _f & [@targettype] & _f & [@target] & _f & [@schema] & _f & [@object] "
        "& _f & [@runs] & _f & [@total] & _f & [@longest] & _f & [@failures] & _f & "
        + _epoch("[@lastend]")
        + ', "")'
    )


def _load_summary(arguments: list[str]) -> str:
    rows, since = arguments
    timed = "NOT ISBLANK([@read]) && [@duration] > 0"
    return (
        f"CONCATENATEX(GROUPBY(FILTER({rows}, [@end] >= {since}), [@code], [@item], "
        "[@schema], [@object], "
        '"@n", SUMX(CURRENTGROUP(), 1), '
        '"@total", SUMX(CURRENTGROUP(), [@duration]), '
        '"@longest", MAXX(CURRENTGROUP(), [@duration]), '
        '"@tread", SUMX(CURRENTGROUP(), [@read]), '
        '"@tinserted", SUMX(CURRENTGROUP(), [@inserted]), '
        '"@tupdated", SUMX(CURRENTGROUP(), [@updated]), '
        '"@tdeleted", SUMX(CURRENTGROUP(), [@deleted]), '
        '"@trejected", SUMX(CURRENTGROUP(), [@rejected]), '
        '"@reloads", SUMX(CURRENTGROUP(), [@reload]), '
        '"@skips", SUMX(CURRENTGROUP(), [@skip]), '
        f'"@timedread", SUMX(CURRENTGROUP(), IF({timed}, [@read])), '
        f'"@timedduration", SUMX(CURRENTGROUP(), IF({timed}, [@duration])), '
        '"@lastend", MAXX(CURRENTGROUP(), [@end])), '
        "_r & [@item] & _q & [@code] & _f & [@schema] & _f & [@object] "
        "& _f & [@n] & _f & [@total] & _f & [@longest] & _f & [@tread] & _f & [@tinserted] "
        "& _f & [@tupdated] & _f & [@tdeleted] & _f & [@trejected] & _f & [@reloads] "
        "& _f & [@skips] & _f & [@timedread] & _f & [@timedduration] & _f & "
        + _epoch("[@lastend]")
        + ', "")'
    )


#: Where a page measure's text begins: the element the renderer draws into
#: and the element holding the page's data.
PAGE_OPENING = (
    '<div id="wd-app" class="wd"></div><script type="text/plain" id="wd-data">'
)
PAGE_CLOSING = "</script>"
_FIELD, _ROW, _TABLE, _LESS = "\ue001", "\ue002", "\ue003", "\ue000"


@dataclass(frozen=True)
class PageMeasure:
    """A page of the Dashboard and the data measures its measure joins."""

    measure: str
    page: str
    sections: tuple[str, ...]


def page_measures(text: str | None = None) -> tuple[PageMeasure, ...]:
    """Every page measure in the fragment, with its data sections in order."""

    pages = []
    for line in (template() if text is None else text).split("\n"):
        found = re.match(r"^\s*measure '([^']+)' = PAGE\(", line)
        if not found:
            continue
        arguments, _ = _arguments(line, line.index("PAGE(") + 4)
        sections = tuple(
            part.strip().strip("[]") for part in _split_top(arguments[1], "&")
        )
        pages.append(PageMeasure(found.group(1), arguments[0].strip('"'), sections))
    return tuple(pages)


def page_text(page: str, sections: Sequence[str], renderer: str) -> str:
    """A page measure's text, joined from its sections' values as DAX joins them."""

    head = f"{_TABLE}page{_FIELD}name{_ROW}{page}"
    data = (head + "".join(sections)).replace("<", _LESS)
    return PAGE_OPENING + data + PAGE_CLOSING + renderer


def size_measure(section: str) -> str:
    """The measure holding a data section's length, measured without joining it."""

    return f"{section} size"


def page_expression(name: str, data: str) -> str:
    """A page measure: its data, or a small page saying it is too large.

    Text past DAX's limit fails before it can be measured, so the size is the
    sum of the sections' size measures. The engine may evaluate both branches
    of an ``IF`` whose condition is a measure, so the sections are joined over
    a table that holds a row only when the page fits, and are never evaluated
    otherwise.
    """

    f, r, t, less = (f"UNICHAR({n})" for n in (57345, 57346, 57347, 57344))
    head = f'{t} & "page" & {f} & "name" & {r} & "{name}"'
    parts = [part.strip() for part in _split_top(data, "&")]
    if not all(part.startswith("[") and part.endswith("]") for part in parts):
        raise AssertionError(f"page {name} joins something other than measures")
    size = " + ".join(f"[{size_measure(part[1:-1])}]" for part in parts)
    joined = " & ".join(parts)
    return "\n".join(
        (
            f"VAR _size = LEN({head}) + {size} + LEN([Renderer])",
            f'VAR _small = {head} & {t} & "toolarge" & {f} & "size" & {f} & "budget" & {r} & _size & {f} & "{PAGE_BUDGET}"',
            f"VAR _fits = FILTER({{1}}, _size <= {PAGE_BUDGET})",
            "RETURN",
            '    "<div id=""wd-app"" class=""wd""></div><script type=""text/plain"" id=""wd-data"">"',
            f"        & IF(_size > {PAGE_BUDGET}, _small, "
            f'CONCATENATEX(_fits, SUBSTITUTE({head} & {joined}, "<", {less}), ""))',
            '        & "</script>" & [Renderer]',
        )
    )


#: Power BI's executeQueries returns at most this many rows of one query.
QUERY_ROWS = 100_000


def _depths(text: str) -> list[int | None]:
    """Each character's bracket depth, or None inside a string, name or comment."""

    out: list[int | None] = [None] * len(text)
    depth, i = 0, 0
    while i < len(text):
        c = text[i]
        if c in "\"'[":
            close = {'"': '"', "'": "'", "[": "]"}[c]
            i += 1
            while i < len(text):
                if text[i] == close:
                    if close != "]" and text[i + 1 : i + 2] == close:
                        i += 2
                        continue
                    break
                i += 1
            i += 1
            continue
        if text.startswith("//", i) or text.startswith("--", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        if c in ")}":
            depth -= 1
        out[i] = depth
        if c in "({":
            depth += 1
        i += 1
    return out


def _without_comments(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c in "\"'[":
            close = {'"': '"', "'": "'", "[": "]"}[c]
            end = i + 1
            while end < len(text):
                if text[end] == close:
                    if close != "]" and text[end + 1 : end + 2] == close:
                        end += 2
                        continue
                    break
                end += 1
            out.append(text[i : end + 1])
            i = end + 1
        elif text.startswith("//", i) or text.startswith("--", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        else:
            out.append(c)
            i += 1
    return "".join(out)


@dataclass(frozen=True)
class SectionParts:
    """A data measure as its variables and the parts its result joins."""

    #: The measure's ``VAR`` declarations, or empty.
    variables: str
    #: The operands of the result's top-level ``&``, in order.
    parts: tuple[str, ...]


def section_parts(expression: str) -> SectionParts:
    """Split a data measure at its final ``RETURN`` and its result's ``&``."""

    expression = _without_comments(expression)
    depths = _depths(expression)
    returns = [
        found.start()
        for found in re.finditer(r"\bRETURN\b", expression)
        if depths[found.start()] == 0
    ]
    variables, result = "", expression
    if returns:
        variables = expression[: returns[-1]].strip()
        result = expression[returns[-1] + len("RETURN") :]
    depths = _depths(result)
    parts, begun = [], 0
    for i, c in enumerate(result):
        if (
            c == "&"
            and depths[i] == 0
            and result[i - 1 : i] != "&"
            and result[i + 1 : i + 2] != "&"
        ):
            parts.append(result[begun:i].strip())
            begun = i + 1
    parts.append(result[begun:].strip())
    return SectionParts(variables, tuple(part for part in parts if part))


@dataclass(frozen=True)
class RowsPart:
    """A part that joins a table's rows: one ``CONCATENATEX`` call."""

    table: str
    row: str
    delimiter: str
    #: Each ordering expression and its direction.
    order: tuple[tuple[str, str], ...] = ()


def rows_part(part: str) -> RowsPart | None:
    """The ``CONCATENATEX`` call ``part`` is, or None when it is anything else."""

    found = re.match(r"CONCATENATEX\s*\(", part)
    if not found:
        return None
    arguments, end = _arguments(part, found.end() - 1)
    if part[end:].strip() or len(arguments) < 2:
        return None
    table, row, *rest = arguments
    delimiter, *ordering = rest or ['""']
    order: list[tuple[str, str]] = []
    for argument in ordering:
        if argument.upper() in ("ASC", "DESC") and order:
            order[-1] = (order[-1][0], argument.upper())
        else:
            order.append((argument, "ASC"))
    return RowsPart(table, row, delimiter, tuple(order))


def _runs(parts: Sequence[str]) -> list[str | RowsPart]:
    """Parts as joined rows, with each run of other parts joined into one."""

    runs: list[str | RowsPart] = []
    for part in parts:
        rows = rows_part(part)
        if rows is not None:
            runs.append(rows)
        elif runs and isinstance(runs[-1], str):
            runs[-1] += " & " + part
        else:
            runs.append(part)
    return runs


def size_expression(expression: str) -> str:
    """A data measure's length, measured row by row and never joined.

    A ``CONCATENATEX`` part is the sum of its rows' and delimiters' lengths;
    any other part is short, and measured by its own length.
    """

    split = section_parts(expression)
    sizes = []
    for rows in _runs(split.parts):
        if isinstance(rows, str):
            sizes.append(f"LEN({rows})")
        elif rows.delimiter == '""':
            sizes.append(f"SUMX({rows.table}, LEN({rows.row}))")
        else:
            sizes.append(
                f"SUMX({rows.table}, LEN({rows.row}) + LEN({rows.delimiter})) "
                f"- LEN({rows.delimiter})"
            )
    total = " + ".join([*sizes, "0"])
    return f"{split.variables}\nRETURN\n    {total}" if split.variables else total


def _with_size_measures(text: str, sections: Sequence[str]) -> str:
    """Add a hidden size measure after each data section's measure."""

    lines, out, i = text.split("\n"), [], 0
    wanted = set(sections)
    while i < len(lines):
        line = lines[i]
        found = re.match(r"^(\s*)measure '((?:[^']|'')+)' = ```\s*$", line)
        name = found.group(2).replace("''", "'") if found else None
        if name not in wanted:
            out.append(line)
            i += 1
            continue
        indent = found.group(1)
        end = i + 1
        while lines[end].strip() != "```":
            end += 1
        body = "\n".join(each.strip() for each in lines[i + 1 : end])
        # The measure's properties run to the blank line that ends it.
        while end + 1 < len(lines) and lines[end + 1].strip():
            end += 1
        out.extend(lines[i : end + 1])
        out.append("")
        out.append(f"{indent}/// The length of [{name}], measured without joining it.")
        quoted = size_measure(name).replace("'", "''")
        out.append(f"{indent}measure '{quoted}' = ```")
        out.extend(indent * 2 + each for each in size_expression(body).split("\n"))
        out.append(indent * 2 + "```")
        out.append(indent * 2 + "displayFolder: Sizes")
        out.append(indent * 2 + "isHidden")
        i = end + 1
    return "\n".join(out)


def measure_expressions(tmdl: str) -> dict[str, str]:
    """Each measure's expression in a table's TMDL.

    The expression may be fenced in backticks, as the fragment writes it, or
    indented beneath the measure, as Fabric returns it.
    """

    lines, found, i = tmdl.split("\n"), {}, 0
    pattern = re.compile(r"^(\s*)measure\s+('(?:[^']|'')+'|[^\s=]+)\s*=\s*(.*)$")
    while i < len(lines):
        match = pattern.match(lines[i])
        i += 1
        if not match:
            continue
        indent, name, rest = len(match.group(1)), match.group(2), match.group(3)
        name = name[1:-1].replace("''", "'") if name.startswith("'") else name
        body: list[str] = []
        if rest.strip() == "```":
            while i < len(lines) and lines[i].strip() != "```":
                body.append(lines[i])
                i += 1
            i += 1
        elif rest.strip():
            body.append(rest)
        else:
            # Expression lines sit deeper than the measure's properties.
            depth = None
            while i < len(lines):
                line = lines[i]
                if line.strip():
                    own = len(line) - len(line.lstrip())
                    depth = own if depth is None else depth
                    if own <= indent or own < depth:
                        break
                body.append(line)
                i += 1
        found[name] = "\n".join(each.strip() for each in body).strip()
    return found


def section_in_parts(expression: str, query) -> str:
    """A data measure's text, read part by part and row by row.

    ``query`` runs one DAX query and returns its rows. Each ``CONCATENATEX``
    part is read as its rows, in its order, and every other part in one row,
    each query declaring the measure's variables. No text read is longer than
    a row, so the result is the text the measure joins whatever its length.
    """

    split = section_parts(expression)
    define = f"DEFINE\n{split.variables}\n" if split.variables else ""
    runs = _runs(split.parts)
    texts, values = {}, {}
    for index, rows in enumerate(runs):
        if isinstance(rows, str):
            texts[f"p{index}"] = rows
            continue
        texts[f"d{index}"] = rows.delimiter
        columns = [f'"v", "" & ({rows.row})'] + [
            f'"o{k}", {by}' for k, (by, _) in enumerate(rows.order)
        ]
        order = ", ".join(f"[o{k}] {way}" for k, (_, way) in enumerate(rows.order))
        found = query(
            f"{define}EVALUATE SELECTCOLUMNS({rows.table}, {', '.join(columns)})"
            + (f"\nORDER BY {order}" if order else "")
        )
        if len(found) >= QUERY_ROWS:
            raise CommandError(
                f"A data section joins {len(found):,} rows or more, more than one "
                "Power BI query returns. Narrow the catalogues the Dashboard reads."
            )
        values[index] = [row.get("[v]") or "" for row in found]
    row = {}
    if texts:
        columns = ", ".join(f'"{key}", "" & ({part})' for key, part in texts.items())
        (row,) = query(f"{define}EVALUATE ROW({columns})")
    return "".join(
        (row.get(f"[d{index}]") or "").join(values[index])
        if index in values
        else row.get(f"[p{index}]") or ""
        for index in range(len(runs))
    )


def catalogue_rows(sources: Sequence[DashboardSource]) -> str:
    """The catalogues section's rows, as a DAX text expression."""

    f, r = "UNICHAR(57345)", "UNICHAR(57346)"
    rows = [
        f'{r} & "{code}" & {f} & {_dax_string(s.label)} & {f} & {_dax_string(s.reference)}'
        for code, s in enumerate(sources, start=1)
    ]
    return "(" + " & ".join(rows) + ")" if rows else '""'


def expand_measures(text: str, sources: Sequence[DashboardSource], mode: str) -> str:
    """The fragment's measure table with every macro expanded."""

    expander = _Expander(sources, mode)
    sections = dict.fromkeys(s for page in page_measures(text) for s in page.sections)
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        page = re.match(r"^(\s*)measure '([^']+)' = PAGE\(", line)
        if page:
            indent = page.group(1)
            arguments, _ = _arguments(line, line.index("PAGE(") + 4)
            name = arguments[0].strip('"')
            body = page_expression(name, arguments[1])
            out.append(f"{indent}measure '{page.group(2)}' = ```")
            out.extend(indent * 2 + each for each in body.split("\n"))
            out.append(indent * 2 + "```")
            i += 1
            continue
        out.append(line)
        i += 1
    text = "\n".join(out)
    text = text.replace('"{mode}"', _dax_string(mode))
    # Import says when it last read the catalogues; Direct Lake reads them live.
    text = text.replace(
        '"{imported}"',
        "FORMAT((MAX('Installation'[Imported at]) - DATE(1970, 1, 1)) * 86400000, \"0\")"
        if mode == IMPORT
        else '""',
    )
    text = text.replace('"{catalogues}"', catalogue_rows(sources))
    text = text.replace('"{several}"', '"1"' if len(sources) > 1 else '"0"')
    return _with_size_measures(_expand_blocks(text, expander), tuple(sections))


def _expand_blocks(text: str, expander: _Expander) -> str:
    """Expand macros, keeping each macro call's expansion on one line."""

    pattern = re.compile(
        r"(?<![A-Z_])(SUM_CATALOGUES|CATALOGUES|TEST_SUMMARY|LOAD_SUMMARY)\("
    )
    while True:
        found = pattern.search(text)
        if not found:
            return text
        start = found.end() - 1
        _, end = _arguments(text, start)
        call = _one_line(text[found.start() : end])
        text = text[: found.start()] + expander.expand(call) + text[end:]


# --- tables ------------------------------------------------------------------


def _column(name: str, sql_type: str, relation: str) -> dict:
    from .semantic_models.binding import semantic_type

    return {
        "name": name,
        "dataType": semantic_type(sql_type, relation, name),
        "sourceColumn": name,
    }


def _source_columns(source: DashboardSource, table: str, wanted) -> list[dict]:
    held = {
        name.casefold(): (name, kind)
        for name, kind in source.columns.get(table, {}).items()
    }
    columns = []
    for name in wanted:
        if name.casefold() not in held:
            raise CommandError(
                f"{source.reference} has no column {name!r} in _.{table}. Build a "
                "project with this version of Weaver into that catalogue first."
            )
        actual, kind = held[name.casefold()]
        columns.append(_column(actual, kind, table))
    return columns


def _onelake(source: DashboardSource) -> str:
    return "Catalogue " + source.alias


def _m_string(value: str) -> str:
    from .semantic_models.binding import m_string

    return m_string(value)


def catalogue_tables(
    sources: Sequence[DashboardSource], mode: str
) -> tuple[list, list]:
    """The model's expressions and catalogue tables, as TMSL-shaped objects."""

    required = required_columns()
    expressions, tables = [], []
    if mode == DIRECT_LAKE:
        for source in sources:
            expressions.append(
                {
                    "name": _onelake(source),
                    "kind": "m",
                    "expression": "\n".join(
                        (
                            "let",
                            "    Source = AzureStorage.DataLake("
                            + _m_string(
                                "https://onelake.dfs.fabric.microsoft.com/"
                                f"{source.workspace_id}/{source.item_id}"
                            )
                            + ", [HierarchicalNavigation=true])",
                            "in",
                            "    Source",
                        )
                    ),
                }
            )
        for model_table, relation in RELATIONS.items():
            for source in sources:
                if relation in OPTIONAL and relation not in source.columns:
                    continue
                name = f"{model_table} {source.alias}"
                tables.append(
                    {
                        "name": name,
                        "isHidden": True,
                        "columns": _source_columns(
                            source, relation, required.get(relation, ())
                        ),
                        "partitions": [
                            {
                                "name": name,
                                "mode": "directLake",
                                "source": {
                                    "type": "entity",
                                    "entityName": relation,
                                    "schemaName": "_",
                                    "expressionSource": _onelake(source),
                                },
                            }
                        ],
                    }
                )
        return expressions, tables
    for model_table, relation in RELATIONS.items():
        wanted = required.get(relation, ())
        columns = None
        partitions = []
        for code, source in enumerate(sources, start=1):
            if relation in OPTIONAL and relation not in source.columns:
                continue
            found = _source_columns(source, relation, wanted)
            columns = columns or found
            if not source.server:
                raise CommandError(
                    f"{source.reference} has no SQL endpoint to import from."
                )
            names = "{" + ", ".join(_m_string(c["sourceColumn"]) for c in found) + "}"
            partitions.append(
                {
                    "name": f"{model_table} {source.alias}",
                    "mode": "import",
                    "source": {
                        "type": "m",
                        "expression": "\n".join(
                            (
                                "let",
                                f"    Source = Sql.Database({_m_string(source.server)}, {_m_string(source.warehouse)}),",
                                f'    Data = Source{{[Schema="_", Item={_m_string(relation)}]}}[Data],',
                                f"    Kept = Table.SelectColumns(Data, {names}),",
                                f'    Labelled = Table.AddColumn(Kept, "Catalogue", each {_m_string(source.label)}, type text),',
                                f'    Coded = Table.AddColumn(Labelled, "Catalogue code", each "{code}", type text)'
                                + (
                                    ',\n    Stamped = Table.AddColumn(Coded, "Imported at", each DateTimeZone.RemoveZone(DateTimeZone.UtcNow()), type datetime)'
                                    if relation == "Installation"
                                    else ""
                                ),
                                "in",
                                "    Stamped"
                                if relation == "Installation"
                                else "    Coded",
                            )
                        ),
                    },
                }
            )
        if not partitions:
            continue
        tables.append(
            {
                "name": model_table,
                "isHidden": True,
                "columns": [
                    *(columns or []),
                    {
                        "name": "Catalogue",
                        "dataType": "string",
                        "sourceColumn": "Catalogue",
                    },
                    {
                        "name": "Catalogue code",
                        "dataType": "string",
                        "sourceColumn": "Catalogue code",
                    },
                    *(
                        [
                            {
                                "name": "Imported at",
                                "dataType": "dateTime",
                                "sourceColumn": "Imported at",
                            }
                        ]
                        if relation == "Installation"
                        else []
                    ),
                ],
                "partitions": partitions,
            }
        )
    return expressions, tables


#: The Scope table's columns, in the order deployment reads a row.
_SCOPE_COLUMNS = (
    "Workspace",
    "Item type",
    "Item name",
    "Target",
    "Object type",
    "Object name",
    "Schema key",
    "Object key",
)


def scope_table(sources: Sequence[DashboardSource]) -> dict:
    """The Filters pane's table, written into the model as deployment read it.

    Static, so it reads no catalogue table, as Direct Lake requires of a
    calculated table, and both modes hold the same rows.
    """

    columns = ("Catalogue code", *_SCOPE_COLUMNS)
    rows = [
        (str(code), *row)
        for code, source in enumerate(sources, start=1)
        for row in source.scope
    ] or [("",) * len(columns)]
    header = ", ".join(f"{_dax_string(c)}, STRING" for c in columns)
    body = ",\n".join(
        "    {" + ", ".join(_dax_string(str(v or "")) for v in row) + "}"
        for row in rows
    )
    return {
        "name": SCOPE,
        "columns": [
            {
                "name": column,
                "dataType": "string",
                "sourceColumn": f"[{column}]",
                **({} if column in SCOPE_FIELDS else {"isHidden": True}),
            }
            for column in columns
        ],
        "partitions": [
            {
                "name": SCOPE,
                "source": {
                    "type": "calculated",
                    "expression": f"DATATABLE({header},\n{{\n{body}\n}})",
                },
            }
        ],
    }


def model_text(sources: Sequence[DashboardSource], mode: str) -> str:
    """The Dashboard model's TMDL over ``sources``."""

    from .semantic_models.render import render_object

    if mode not in MODES:
        raise AssertionError(f"unknown Dashboard mode {mode!r}")
    text = template()
    head, _, measures = text.partition(
        "\n/// Every measure of the Catalogue Dashboard."
    )
    measures = "/// Every measure of the Catalogue Dashboard." + measures
    expressions, tables = catalogue_tables(sources, mode)
    tables.append(scope_table(sources))
    unit = "    "
    rendered = [head.rstrip("\n")]
    for expression in expressions:
        rendered.append(render_object("expression", expression, unit=unit).rstrip("\n"))
    for table in tables:
        rendered.append(render_object("table", table, unit=unit).rstrip("\n"))
    rendered.append(expand_measures(measures, sources, mode).rstrip("\n"))
    return "\n\n".join(rendered) + "\n"


__all__ = [
    "DIRECT_LAKE",
    "DIRECT_LAKE_CATALOGUES",
    "DashboardSource",
    "IMPORT",
    "MODES",
    "OPTIONAL",
    "PAGE_BUDGET",
    "RELATIONS",
    "SCOPE",
    "SCOPE_FIELDS",
    "PageMeasure",
    "page_measures",
    "page_text",
    "declared_columns",
    "model_text",
    "required_columns",
]
