"""Native SQL card resolution: template-tag substitution + sqlglot (SPEC.md section 7.4).

A native card's SQL is the *hard* parsing problem dbt's compiled_code is not: it is
written against the warehouse by hand and it is not valid SQL until Metabase has
substituted its template tags. So resolution runs in two passes -- substitute, then
parse -- and every step that cannot be completed degrades instead of raising.

Called from resolve/metabase.py, which owns the coverage counters and the edges. Pure
string/AST work: no filesystem, no network (SPEC.md section 4 seam).
"""

import re
from typing import Any, NamedTuple

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify as _sqlglot_qualify
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.schema import MappingSchema
from sqlglot.tokens import TokenType

# Metabase's template-tag syntax. `{{...}}` and `[[...]]` never nest in a valid card,
# so a non-greedy single pass over each is the whole grammar.
_TAG_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_OPTIONAL_RE = re.compile(r"\[\[(.*?)\]\]", re.DOTALL)
_CARD_TAG_RE = re.compile(r"^#\s*(\d+)")
_SNIPPET_TAG_RE = re.compile(r"^snippet\s*:\s*(.+)$", re.IGNORECASE)
# table-level fallback when the SQL does not parse at all: only names that resolve to a
# real Metabase table survive, so a CTE or a typo never reaches the graph as a "table"
_FROM_RE = re.compile(
    r"\b(?:from|join)\s+([A-Za-z_][\w$]*(?:\s*\.\s*[A-Za-z_][\w$]*){0,2})", re.IGNORECASE
)

# One neutral literal per tag type, chosen so the substituted SQL parses -- nothing here
# is ever executed, so the only requirement is that sqlglot accepts it in the position
# the author used the tag in. A field-filter (`dimension`) tag stands in for a whole
# boolean condition, which is why it substitutes a predicate rather than a value.
_TAG_LITERALS = {
    "number": "1",
    "boolean": "TRUE",
    "date": "'1970-01-01'",
    "datetime": "'1970-01-01'",
    "temporal-unit": "'day'",
    "dimension": "1 = 1",
}
_DEFAULT_TAG_LITERAL = "'stitch'"
# a card reference is a subquery in Metabase; the placeholder keeps the SQL parseable and
# deliberately exposes no column of its own, so nothing physical is ever attributed to it
# (the referenced card's own fields arrive through the card-on-card machinery instead)
_CARD_PLACEHOLDER = "(select 1 as stitch_card_ref)"
_MAX_SNIPPET_DEPTH = 3
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _error_text(exc: Exception) -> str:
    """First line of a sqlglot error, without its ANSI highlighting or SQL echo.

    The reason string is stored in graph.json and printed by `stitch doctor`: escape codes
    would corrupt both, and the echoed fragment would put a card's SQL somewhere it is not
    expected to appear.
    """
    return _ANSI_RE.sub("", str(exc).splitlines()[0].strip())


class Snippets(NamedTuple):
    """Native-query snippets, indexed both ways a tag can name one."""

    by_name: dict[str, str]
    by_id: dict[int, str]


class TableIndex(NamedTuple):
    """One Metabase database's tables, indexed the way a SQL identifier arrives.

    by_qualified keys are (schema, table); by_name maps a bare table name to
    every table id carrying it (a native query has no schema context, so a bare name is
    only usable when it is unique); location gives a table id's (schema, name) in
    Metabase's own casing; columns is the {table_id: {column: field_id}} map and
    field_ids its flattened values, for validating a field id a template tag names.
    T-SQL requires exact identifier spelling by default (Fabric can be case-sensitive).
    database is the physical database name from connection metadata, not its display name.
    """

    by_qualified: dict[tuple[str, str], int]
    by_name: dict[str, list[int]]
    location: dict[int, tuple[str, str]]
    columns: dict[int, dict[str, int]]
    field_ids: set[int]
    database: str | None = None
    case_sensitive: bool = False

    def key(self, identifier: str) -> str:
        return identifier if self.case_sensitive else identifier.casefold()


class NativeField(NamedTuple):
    """One field a native card consumes. exact is True only for a field id read out of a
    field-filter template tag -- structured metadata, as certain as an MBQL ref. Anything
    sqlglot resolved out of the SQL text is `parsed`."""

    field_id: int
    exact: bool
    evidence: dict[str, Any]


class NativeResolution(BaseModel):
    """What resolve/metabase.py needs to turn one native card into graph edges.

    fields are the consumed mb_fields; upstream_cards the cards this one reads from
    (`{{#123-card}}` tags), for the existing transitive machinery; tables the physical
    tables the SQL names, for the table-level degrade; problems the itemized failures
    (same shape as the MBQL walk's, so `stitch doctor` renders them unchanged).
    """

    fields: list[NativeField] = Field(default_factory=list)
    upstream_cards: list[int] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    problems: list[dict[str, Any]] = Field(default_factory=list)


def native_text(stage_or_query: Any) -> tuple[str, dict[str, Any]]:
    """(SQL text, template tags) out of either native shape.

    Legacy is `dataset_query.native` = {"query": sql, "template-tags": {...}}; MBQL 5 is
    a first stage whose `native` is the SQL string itself, with the tags beside it on the
    stage. Both spellings of the tag container are read, because instances in the wild
    emit the dict form inside a stage too.
    """
    if not isinstance(stage_or_query, dict):
        return "", {}
    native = stage_or_query.get("native")
    if isinstance(native, dict):
        sql = native.get("query")
        tags = native.get("template-tags")
    else:
        sql = native
        tags = stage_or_query.get("template-tags")
    return (
        sql if isinstance(sql, str) else "",
        tags if isinstance(tags, dict) else {},
    )


def resolve_native_sql(
    raw_sql: str,
    template_tags: dict[str, Any],
    snippets: Snippets,
    index: TableIndex | None,
    *,
    dialect: str = "snowflake",
) -> NativeResolution:
    """Resolve one native card's SQL to the mb_fields it consumes.

    Pass 1 -- substitution (`_substitute`), because the stored SQL is a template:
      * `{{variable}}` becomes a neutral literal chosen by the tag's declared type. The
        value is irrelevant to lineage; only the shape has to parse.
      * `{{field_filter}}` (a `dimension` tag) becomes `1 = 1`, and the tag's own field
        ref is recorded as a consumed field with confidence exact -- it names a field id
        outright, so parsing never enters into it.
      * `[[optional clauses]]` keep their contents and lose their brackets. The other
        reading -- drop the clause -- is the wrong kind of conservative here: a column
        only referenced inside an optional filter still breaks this card when it is
        renamed, and a blast radius that misses it is a false negative in the one report
        the tool exists to produce. Keeping the clause can over-report consumption; that
        is the direction to err in.
      * `{% snippet %}` / `{{snippet: name}}` inline the snippet's SQL when it was
        fetched, recursively (a snippet may use snippets), depth-capped. An unknown
        snippet substitutes empty and is recorded -- the card still resolves whatever
        the rest of its SQL supports.
      * `{{#123-card}}` records card 123 as upstream (the caller routes it through the
        same transitive resolution as MBQL card-on-card) and substitutes a column-less
        subquery placeholder, so nothing physical is attributed to it here.

    Pass 2 -- parse and resolve. Table references are rewritten to the canonical
    `schema.table` Metabase knows them by. T-SQL catalog qualifiers must match the
    physical connection database; a card's database id alone does not rule out a
    cross-warehouse query. Snowflake retains its historical catalog handling.
    sqlglot then qualifies the query against a schema map built from those tables --
    which is what resolves unqualified columns and expands `select *` -- and every column
    that lands on a physical table becomes that table's field.

    Failure degrades, never raises: an unparseable card falls back to the table names its
    SQL mentions (`tables`), a table Metabase does not know, a column its metadata does
    not list, and a column no source claims are each recorded in `problems`. The caller
    counts a native card as resolved only when `problems` is empty.
    """
    result = NativeResolution()
    sql = _substitute(raw_sql, template_tags, snippets, index, result, depth=0)
    if not sql.strip():
        result.problems.append({"ref": None, "reason": "native SQL is empty"})
        return result
    if index is None:
        result.problems.append({"ref": None, "reason": "native card's database is not in scope"})
        return result
    tsql = dialect == "tsql"
    if tsql and index.case_sensitive:
        # Unlike SQL Server's usual defaults, Fabric Warehouse may distinguish
        # identifiers solely by case. A lowercased AST loses that distinction.
        dialect = "tsql, normalization_strategy=case_sensitive"
    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except SqlglotError as exc:
        result.problems.append(
            {"ref": None, "reason": f"native SQL parse failure: {_error_text(exc)}"}
        )
        result.tables = _tables_by_tsql_tokens(sql, index) if tsql else _tables_by_regex(sql, index)
        return result

    referenced = _canonicalize_tables(parsed, index, result, tsql=tsql)
    unknown_table = bool(result.problems)
    result.tables = sorted(f"{schema}.{table}" for schema, table in referenced.values())
    mapping: dict[str, Any] = {}
    for table_id, (schema, table) in referenced.items():
        mapping.setdefault(schema, {})[table] = dict.fromkeys(
            index.columns.get(table_id, {}), "TEXT"
        )
    try:
        qualified = _sqlglot_qualify(
            parsed,
            schema=MappingSchema(mapping, dialect=dialect),
            dialect=dialect,
            validate_qualify_columns=False,
            # a hand-written card outliving a Metabase metadata sync is normal; without
            # this, one column the field map is missing raises and costs the whole card
            allow_partial_qualification=True,
        )
    except SqlglotError as exc:
        result.problems.append(
            {"ref": None, "reason": f"native SQL parse failure: {_error_text(exc)}"}
        )
        return result
    # a card reference substitutes a column-less placeholder, so columns selected out of it
    # are unattributable by construction -- the referenced card owns them, not a table
    _collect_columns(
        qualified,
        index,
        result,
        report_unattributed=not unknown_table and not result.upstream_cards,
        tsql=tsql,
    )
    # a field can arrive twice (a field filter on a column the SQL also names); the exact
    # ref wins, and sorting keeps the caller's edge order independent of walk order
    deduped: dict[int, NativeField] = {}
    for field in result.fields:
        previous = deduped.get(field.field_id)
        if previous is None or (field.exact and not previous.exact):
            deduped[field.field_id] = field
    result.fields = [deduped[field_id] for field_id in sorted(deduped)]
    # a card that only reads another card resolves no column of its own, and legitimately:
    # its fields arrive from the referenced card, not from this SQL
    if not result.fields and not result.problems and not result.upstream_cards:
        result.problems.append({"ref": None, "reason": "native SQL references no known column"})
    return result


def _substitute(
    sql: str,
    template_tags: dict[str, Any],
    snippets: Snippets,
    index: TableIndex | None,
    result: NativeResolution,
    depth: int,
) -> str:
    """Metabase's own substitution pass, done for lineage instead of execution."""
    without_optional = _OPTIONAL_RE.sub(lambda match: match.group(1), sql)
    return _TAG_RE.sub(
        lambda match: _substitute_tag(
            match.group(1).strip(), template_tags, snippets, index, result, depth
        ),
        without_optional,
    )


def _substitute_tag(
    inner: str,
    template_tags: dict[str, Any],
    snippets: Snippets,
    index: TableIndex | None,
    result: NativeResolution,
    depth: int,
) -> str:
    card_match = _CARD_TAG_RE.match(inner)
    if card_match:
        result.upstream_cards.append(int(card_match.group(1)))
        return _CARD_PLACEHOLDER
    snippet_match = _SNIPPET_TAG_RE.match(inner)
    tag = template_tags.get(inner) if isinstance(template_tags.get(inner), dict) else {}
    tag_type = str(tag.get("type") or "")
    if snippet_match or tag_type == "snippet":
        name = (
            snippet_match.group(1).strip() if snippet_match else str(tag.get("snippet-name") or "")
        )
        return _substitute_snippet(name, tag, template_tags, snippets, index, result, depth)
    if tag_type == "card":
        card_id = tag.get("card-id")
        if isinstance(card_id, int):
            result.upstream_cards.append(card_id)
        else:
            result.problems.append({"ref": inner, "reason": "card template tag has no card id"})
        return _CARD_PLACEHOLDER
    if tag_type == "dimension":
        _record_dimension_tag(inner, tag, index, result)
    # an undeclared tag is still a value the author wrote somewhere; a string literal is
    # the substitution most positions accept, and nothing here is executed
    return _TAG_LITERALS.get(tag_type, _DEFAULT_TAG_LITERAL)


def _substitute_snippet(
    name: str,
    tag: dict[str, Any],
    template_tags: dict[str, Any],
    snippets: Snippets,
    index: TableIndex | None,
    result: NativeResolution,
    depth: int,
) -> str:
    snippet_id = tag.get("snippet-id")
    content = snippets.by_name.get(name.casefold())
    if content is None and isinstance(snippet_id, int):
        content = snippets.by_id.get(snippet_id)
    if content is None:
        result.problems.append(
            {"ref": f"snippet: {name}" if name else "snippet", "reason": "snippet not available"}
        )
        return ""
    if depth >= _MAX_SNIPPET_DEPTH:
        result.problems.append(
            {"ref": f"snippet: {name}", "reason": "snippet nesting too deep to inline"}
        )
        return ""
    return _substitute(content, template_tags, snippets, index, result, depth + 1)


def _record_dimension_tag(
    inner: str, tag: dict[str, Any], index: TableIndex | None, result: NativeResolution
) -> None:
    """A field-filter tag names its field outright -- the one exact ref a native card has."""
    dimension = tag.get("dimension")
    if not isinstance(dimension, list) or len(dimension) < 2 or dimension[0] != "field":
        result.problems.append({"ref": inner, "reason": "field filter tag has no field ref"})
        return
    # MBQL 5 moved the options map into the middle of a ref: ["field", {opts}, id]
    target = dimension[2] if len(dimension) > 2 and isinstance(dimension[1], dict) else dimension[1]
    if not isinstance(target, int) or index is None or target not in index.field_ids:
        result.problems.append({"ref": inner, "reason": "field filter tag names an unknown field"})
        return
    result.fields.append(
        NativeField(target, True, {"source": "template_tag", "clauses": ["template-tag.dimension"]})
    )


def _canonicalize_tables(
    parsed: exp.Expression, index: TableIndex, result: NativeResolution, *, tsql: bool
) -> dict[int, tuple[str, str]]:
    """Rewrite every resolvable table reference to `schema.table`, and report the rest.

    A native query names tables however the author felt like: bare, schema-qualified, or
    fully qualified with the warehouse database. For T-SQL, only the catalog of the
    actual connection database is accepted; Snowflake continues dropping the catalog.
    This keeps the SQLGlot schema map at one depth without conflating Fabric warehouses.
    """
    cte_names = {index.key(cte.alias_or_name) for cte in parsed.find_all(exp.CTE)}
    referenced: dict[int, tuple[str, str]] = {}
    for table in parsed.find_all(exp.Table):
        if not table.name or (
            not table.catalog and not table.db and index.key(table.name) in cte_names
        ):
            continue
        if tsql and (reason := _tsql_catalog_problem(table, index)):
            result.problems.append({"ref": table.sql(dialect="tsql"), "reason": reason})
            continue
        table_id = _lookup_table(table.db, table.name, index)
        if table_id is None:
            written = ".".join(part for part in (table.catalog, table.db, table.name) if part)
            result.problems.append(
                {"ref": written, "reason": "table not found in Metabase metadata"}
            )
            continue
        schema, name = index.location[table_id]
        referenced[table_id] = (schema, name)
        table.set("catalog", None)
        table.set("db", exp.to_identifier(schema))
        table.set("this", exp.to_identifier(name))
    return referenced


def _tsql_catalog_problem(table: exp.Table | exp.Column, index: TableIndex) -> str | None:
    """Cross-database/linked-server objects are outside the synced metadata boundary."""
    if len(table.parts) > (4 if isinstance(table, exp.Column) else 3):
        return "linked-server reference is outside the Metabase connection"
    if not table.catalog:
        return None
    if index.database is None:
        return "connection database name is unavailable; cannot verify the SQL catalog"
    if table.catalog != index.database:
        return "SQL catalog is outside the Metabase connection database"
    return None


def _is_alias_reference(column: exp.Column, outputs: set[str], index: TableIndex) -> bool:
    """True for a bare column that names one of the query's own outputs from a clause where
    an output alias is legal. In the projection itself an alias is not in scope, so a column
    there that happens to share an output's name is still a column that failed to resolve."""
    if index.key(column.name) not in outputs:
        return False
    node = column.parent
    while node is not None and not isinstance(node, exp.Select):
        if isinstance(node, exp.Order | exp.Group | exp.Having | exp.Qualify | exp.Distinct):
            return True
        node = node.parent
    return False


def _lookup_table(db: str, name: str, index: TableIndex) -> int | None:
    """Table id for a written reference; a bare name only when it is unambiguous."""
    if db:
        return index.by_qualified.get((index.key(db), index.key(name)))
    candidates = index.by_name.get(index.key(name), [])
    return candidates[0] if len(candidates) == 1 else None


def _collect_columns(
    qualified: exp.Expression,
    index: TableIndex,
    result: NativeResolution,
    report_unattributed: bool,
    *,
    tsql: bool,
) -> None:
    """Every column of the qualified query that lands on a physical table.

    sqlglot's scopes carry the alias -> source map, so a column's table alias resolves to
    the exp.Table it came from (or to a CTE/subquery scope, which is not a consumption --
    the columns it selects were already collected in its own scope).

    A column can still be unqualified after the qualify pass for two very different
    reasons, and they must not be conflated: it is an ORDER BY/GROUP BY/HAVING/QUALIFY
    reference to one of this query's own output aliases (nothing to resolve, and normal),
    or the field map has no such column so qualification had nothing to attach it to (a
    real gap, reported). In the second case a lone physical source in scope still tells
    us which table it was meant to be, which is the more useful thing to say.

    report_unattributed is False when the query already explains its own unattributable
    columns -- a table reported unknown, or a card reference standing in for a whole
    subquery. Itemizing each column then adds noise to `stitch doctor`, not information.
    """
    seen: set[int] = set()
    for scope in traverse_scope(qualified):
        outputs = {index.key(name) for name in scope.expression.named_selects}
        for column in scope.columns:
            if tsql and (reason := _tsql_catalog_problem(column, index)):
                result.problems.append({"ref": column.sql(dialect="tsql"), "reason": reason})
                continue
            source = scope.sources.get(column.table)
            if not isinstance(source, exp.Table):
                if column.table or _is_alias_reference(column, outputs, index):
                    continue
                physical = [src for src in scope.sources.values() if isinstance(src, exp.Table)]
                if len(physical) != 1:
                    if report_unattributed:
                        result.problems.append(
                            {"ref": column.name, "reason": "column matches no source"}
                        )
                    continue
                source = physical[0]
            # Rejected cross-warehouse tables were deliberately not canonicalized;
            # qualification can still leave a column attached to them. Never look
            # up that source by only its schema/table.
            if tsql and (source.catalog or len(source.parts) > 2):
                continue
            if tsql and column.db and column.db != source.db:
                result.problems.append(
                    {
                        "ref": column.sql(dialect="tsql"),
                        "reason": "column schema does not match source",
                    }
                )
                continue
            table_id = index.by_qualified.get((index.key(source.db), index.key(source.name)))
            if table_id is None:
                continue  # its table was already reported unknown
            # sqlglot upper-cases identifiers for Snowflake, so the AST is no place to read
            # a table's name from -- evidence carries Metabase's own spelling
            schema, table = index.location[table_id]
            field_id = index.columns.get(table_id, {}).get(index.key(column.name))
            if field_id is None:
                result.problems.append(
                    {
                        "ref": f"{schema}.{table}.{column.name}",
                        "reason": "column not listed in Metabase metadata",
                    }
                )
                continue
            if field_id in seen:
                continue
            seen.add(field_id)
            result.fields.append(
                NativeField(field_id, False, {"source": "native_sql", "table": f"{schema}.{table}"})
            )


def _tables_by_regex(sql: str, index: TableIndex) -> list[str]:
    """Table-level degrade for SQL that would not parse: the FROM/JOIN targets that are
    real Metabase tables. Anything else the regex catches -- a CTE, a table function, a
    typo -- fails the metadata lookup and never reaches the graph."""
    tables: set[str] = set()
    for written in _FROM_RE.findall(sql):
        parts = [part.strip() for part in written.split(".")]
        table_id = _lookup_table(parts[-2] if len(parts) > 1 else "", parts[-1], index)
        if table_id is not None:
            schema, name = index.location[table_id]
            tables.add(f"{schema}.{name}")
    return sorted(tables)


def _tables_by_tsql_tokens(sql: str, index: TableIndex) -> list[str]:
    """Recover complete FROM/JOIN names from a broken T-SQL query, not literals/comments.

    The T-SQL tokenizer understands bracket escapes and dots inside identifiers. Unlike
    splitting a regex match on dots, it preserves the warehouse qualifier for verification.
    If lexing itself fails, the prefix is not reliable: report only the parse failure.
    """
    try:
        tokens = sqlglot.tokenize(sql, read="tsql")
    except SqlglotError:
        return []
    names = {TokenType.IDENTIFIER, TokenType.VAR}
    tables: set[str] = set()
    # A bare CTE reference is not a physical table. If a WITH is present and
    # parsing failed, avoid guessing whether bare names are CTEs or relations.
    has_with = any(token.token_type == TokenType.WITH for token in tokens)
    for i, token in enumerate(tokens[:-1]):
        if token.token_type not in (TokenType.FROM, TokenType.JOIN):
            continue
        start = i + 1
        if tokens[start].token_type not in names:
            continue
        end = start + 1
        # Consume the entire dotted name, including omitted schema components;
        # a truncated prefix of a foreign catalog must not look like a local table.
        while end < len(tokens) and tokens[end].token_type == TokenType.DOT:
            end += 1
            if end < len(tokens) and tokens[end].token_type in names:
                end += 1
        if tokens[end - 1].token_type not in names or (
            end < len(tokens) and tokens[end].token_type == TokenType.L_PAREN
        ):
            continue
        written = sql[tokens[start].start : tokens[end - 1].end + 1]
        try:
            table = sqlglot.parse_one(written, into=exp.Table, dialect="tsql")
        except SqlglotError:
            continue
        if not isinstance(table, exp.Table) or _tsql_catalog_problem(table, index):
            continue
        if has_with and not table.db:
            continue
        table_id = _lookup_table(table.db, table.name, index)
        if table_id is not None:
            schema, name = index.location[table_id]
            tables.add(f"{schema}.{name}")
    return sorted(tables)
