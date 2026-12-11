"""Resolve raw Metabase payloads into graph nodes and edges (SPEC.md section 7.4)."""

from collections import deque
from collections.abc import Callable
from fnmatch import fnmatch
from typing import Any, NamedTuple

from pydantic import BaseModel, Field

from stitch_lineage.graph.schema import (
    Confidence,
    Edge,
    EdgeType,
    Node,
    NodeType,
    mb_card_node_id,
    mb_dashboard_node_id,
    mb_field_node_id,
)
from stitch_lineage.payloads import MetabasePayload
from stitch_lineage.resolve.dialects import metabase_dialect
from stitch_lineage.resolve.native_sql import (
    NativeResolution,
    Snippets,
    TableIndex,
    native_text,
    resolve_native_sql,
)

# Metabase ships two dataset_query shapes and both are live in the wild:
#   legacy  {"type": "query", "query": {...}}      -- nested one level per source-query
#   MBQL 5  {"lib/type": "mbql/query", "stages": [...]} -- a flat chain of stages
# Everything below walks them through shared helpers so the evidence vocabulary,
# confidence rules and coverage counters are identical on both.
#
# The shape vocabulary here (CLAUSE_KEYS, STAGE_CLAUSE_LABELS, query_kind, ref_parts,
# collect_refs, is_native_stage) is public because `stitch mend` rewrites what this module
# reads (mend/rewrite.py): rewriting is the inverse of the walk, and two independent
# notions of "where a field ref can hide" would drift on the first Metabase upgrade.
CLAUSE_KEYS = ("fields", "breakout", "aggregation", "filter", "expressions", "order-by")

# MBQL 5 renamed `filter` to `filters`; the clause LABEL stays `filter` so a Metabase
# upgrade does not rewrite every edge's evidence in graph.json.
STAGE_CLAUSE_LABELS = {
    "fields": "fields",
    "breakout": "breakout",
    "aggregation": "aggregation",
    "filters": "filter",
    "expressions": "expressions",
    "order-by": "order-by",
}

LEGACY_QUERY = "legacy"
STAGE_QUERY = "stages"
NATIVE_QUERY = "native"
_QUERY_TYPES = {LEGACY_QUERY: "query", STAGE_QUERY: "query", NATIVE_QUERY: "native"}


class MetabaseResolution(BaseModel):
    """Output of resolve_metabase: the Metabase side of the graph plus coverage counters.

    Coverage fields map 1:1 onto graph.schema.Coverage; the CLI copies them over.
    unresolved_field_refs itemizes the field refs behind unresolved_cards entries
    (card_id, the raw ref, a reason) for `stitch doctor`.
    """

    nodes: list[Node] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)
    mbql_cards_resolved: int = 0
    mbql_cards_total: int = 0
    native_cards_resolved: int = 0
    native_cards_total: int = 0
    dashboards: int = 0
    dashboards_total: int = 0
    unresolved_cards: list[int] = Field(default_factory=list)
    unresolved_field_refs: list[dict[str, Any]] = Field(default_factory=list)


def collection_index(collections: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    """Index collections by id, each with its full name path ("Archive 2020/Old dashboards")."""
    by_id = {col.get("id"): col for col in collections if isinstance(col, dict)}
    indexed: dict[Any, dict[str, Any]] = {}
    for col_id, col in by_id.items():
        ancestors = []
        location = col.get("location")
        if isinstance(location, str):
            for part in location.strip("/").split("/"):
                if part.isdigit():
                    ancestor = by_id.get(int(part))
                    if ancestor is not None:
                        ancestors.append(str(ancestor.get("name", "")))
        name = str(col.get("name", ""))
        indexed[col_id] = {
            "name": name,
            "path": "/".join([*ancestors, name]),
            "personal_owner_id": col.get("personal_owner_id"),
        }
    return indexed


def _collection_path_of(indexed: dict[Any, dict[str, Any]], collection_id: Any) -> str | None:
    """A card's collection as a breadcrumb ("Growth/Retention"); None when it has none.

    Metabase's root collection has no entry (collection_id is null there), and a card
    can outlive the collection listing it came with -- neither is worth a fake name.
    """
    entry = indexed.get(collection_id)
    path = str(entry.get("path", "")) if entry else ""
    return path or None


def collection_ids_matching(collections: list[dict[str, Any]], patterns: list[str]) -> set[Any]:
    excluded: set[Any] = set()
    for col_id, info in collection_index(collections).items():
        is_personal = info["personal_owner_id"] is not None
        for pattern in patterns:
            if (
                fnmatch(info["name"], pattern)
                or fnmatch(info["path"], pattern)
                or (is_personal and fnmatch("Personal", pattern))
            ):
                excluded.add(col_id)
                break
    return excluded


def _card_source_id(value: Any) -> int | None:
    """ "card__123" -> 123, anything else -> None."""
    if isinstance(value, str) and value.startswith("card__"):
        suffix = value.removeprefix("card__")
        if suffix.isdigit():
            return int(suffix)
    return None


def _source_card_id(container: dict[str, Any]) -> int | None:
    """Card a query/stage reads from: MBQL 5 "source-card": N, legacy "card__N"."""
    source_card = container.get("source-card")
    if isinstance(source_card, int):
        return source_card
    return _card_source_id(container.get("source-table"))


def ref_parts(ref: list[Any]) -> tuple[Any, dict[str, Any] | None]:
    """(target, opts) of a clause ref, for either argument order.

    Legacy puts the id/name first: ["field", <id-or-name>, opts]. MBQL 5 moved the
    options map into the middle: ["field", opts, <id-or-name>]. The dict is the
    discriminator -- a legacy ref never carries one in position 1.
    """
    if len(ref) > 2 and isinstance(ref[1], dict):
        return ref[2], ref[1]
    target = ref[1] if len(ref) > 1 else None
    opts = ref[2] if len(ref) > 2 and isinstance(ref[2], dict) else None
    return target, opts


class Ref(NamedTuple):
    """One collected field ref: the raw clause (verbatim, for `stitch doctor`), its
    shape-normalized target (field id or column name) and opts, the clause label it
    sits under, whether it came from opts["source-field"], and the join aliases of the
    query level that owns it -- a live dict, fully populated once the walk ends. Aliases
    are per-level on purpose: a nested source-query (or another stage) may reuse an
    outer alias for a different table. The source context travels with the ref too,
    so a joined subquery never resolves a bare name against the outer source."""

    raw: Any
    target: Any
    opts: dict[str, Any] | None
    clause: str
    is_source_field: bool
    join_aliases: dict[str, Any]
    context: tuple[str, Any] | None = None


def collect_refs(
    node: Any,
    clause: str,
    refs: list[Ref],
    join_aliases: dict[str, Any],
    upstream_cards: list[int],
    context: tuple[str, Any] | None = None,
) -> None:
    """Recursively collect field refs of either shape with the clause they sit in.

    opts["source-field"] (implicit join through an FK) is emitted as an extra ref
    flagged is_source_field=True as query evidence (SPEC.md section 7.4).
    A ["metric", ...] ref points at a saved metric card, so it is recorded as an
    upstream card and its fields propagate through the card-on-card machinery.
    """
    if isinstance(node, list):
        head = node[0] if node else None
        if head == "field" and len(node) >= 2:
            target, opts = ref_parts(node)
            refs.append(Ref(node, target, opts, clause, False, join_aliases, context))
            source_field = opts.get("source-field") if isinstance(opts, dict) else None
            if source_field is not None:
                refs.append(
                    Ref(
                        ["field", source_field, None],
                        source_field,
                        None,
                        clause,
                        True,
                        join_aliases,
                        context,
                    )
                )
            return
        if head == "metric" and len(node) >= 2:
            metric_card, _ = ref_parts(node)
            if isinstance(metric_card, int):
                upstream_cards.append(metric_card)
            return
        for item in node:
            collect_refs(item, clause, refs, join_aliases, upstream_cards, context)
    elif isinstance(node, dict):
        for value in node.values():
            collect_refs(value, clause, refs, join_aliases, upstream_cards, context)


def _walk_query(
    query: dict[str, Any],
    prefix: str,
    refs: list[Ref],
    upstream_cards: list[int],
) -> None:
    """Walk a legacy MBQL query, descending into source-query and joins.

    Each nesting level owns its join-alias scope, so a nested source-query reusing an
    outer alias for a different table resolves against its own join.
    """
    aliases: dict[str, Any] = {}
    context = _source_context(query)
    upstream = _source_card_id(query)
    if upstream is not None:
        upstream_cards.append(upstream)
    for key in CLAUSE_KEYS:
        if key in query:
            collect_refs(query[key], f"{prefix}{key}", refs, aliases, upstream_cards, context)
    joins = query.get("joins")
    for join in joins if isinstance(joins, list) else []:
        if not isinstance(join, dict):
            continue
        if isinstance(join.get("alias"), str):
            aliases.setdefault(join["alias"], _source_context(join))
        join_upstream = _source_card_id(join)
        if join_upstream is not None:
            upstream_cards.append(join_upstream)
        if "condition" in join:
            collect_refs(
                join["condition"],
                f"{prefix}joins.condition",
                refs,
                aliases,
                upstream_cards,
                context,
            )
        if isinstance(join.get("fields"), list):
            collect_refs(
                join["fields"], f"{prefix}joins.fields", refs, aliases, upstream_cards, context
            )
        if isinstance(join.get("source-query"), dict):
            _walk_query(join["source-query"], f"{prefix}joins.source-query.", refs, upstream_cards)
    if isinstance(query.get("source-query"), dict):
        _walk_query(query["source-query"], f"{prefix}source-query.", refs, upstream_cards)


def is_native_stage(stage: Any) -> bool:
    """True for an MBQL 5 native stage: {"lib/type": "mbql.stage/native", "native": <sql>}.

    Both the lib/type tag and the native payload are accepted -- instances in the wild
    also emit the "mbql/stage/native" spelling.
    """
    if not isinstance(stage, dict):
        return False
    return "native" in str(stage.get("lib/type", "")) or stage.get("native") is not None


def _walk_stages(
    stages: list[Any],
    prefix: str,
    refs: list[Ref],
    upstream_cards: list[int],
) -> None:
    """Walk an MBQL 5 stage chain -- the flat equivalent of nested source-query.

    Stage 0 is the innermost source and keeps bare clause labels, so a single-stage
    MBQL 5 query yields exactly the evidence its legacy twin would; each later stage
    consumes the previous stage's output and is labelled stage1./stage2./... .

    Each stage (and each join subquery) owns its join-alias scope, exactly as a legacy
    nesting level does: a ref's join-alias names a join of its own stage.
    """
    context = _stage_context(stages)
    for index, stage in enumerate(stages):
        if not isinstance(stage, dict):
            continue
        scope: dict[str, Any] = {}
        context = _stage_context([stage]) or context
        stage_prefix = prefix if index == 0 else f"{prefix}stage{index}."
        upstream = _source_card_id(stage)
        if upstream is not None:
            upstream_cards.append(upstream)
        if is_native_stage(stage):
            continue
        for key, label in STAGE_CLAUSE_LABELS.items():
            if key in stage:
                collect_refs(
                    stage[key], f"{stage_prefix}{label}", refs, scope, upstream_cards, context
                )
        joins = stage.get("joins")
        for join in joins if isinstance(joins, list) else []:
            if not isinstance(join, dict):
                continue
            join_stages = join.get("stages") if isinstance(join.get("stages"), list) else []
            if isinstance(join.get("alias"), str):
                scope.setdefault(join["alias"], _stage_context(join_stages))
            # MBQL 5 pluralized `condition` -> `conditions`; the label stays singular
            for key, label in (("conditions", "joins.condition"), ("fields", "joins.fields")):
                if key in join:
                    collect_refs(
                        join[key], f"{stage_prefix}{label}", refs, scope, upstream_cards, context
                    )
            if join_stages:
                _walk_stages(
                    join_stages, f"{stage_prefix}joins.source-query.", refs, upstream_cards
                )


def _source_context(query: dict[str, Any]) -> tuple[str, Any] | None:
    """Innermost source of a legacy query: ("table", table_id) or ("card", card_id)."""
    while isinstance(query.get("source-query"), dict):
        query = query["source-query"]
    card_id = _source_card_id(query)
    if card_id is not None:
        return ("card", card_id)
    source = query.get("source-table")
    return ("table", source) if isinstance(source, int) else None


def _stage_context(stages: list[Any]) -> tuple[str, Any] | None:
    """Innermost source of an MBQL 5 chain -- stage 0, the _source_context twin."""
    first = next((stage for stage in stages if isinstance(stage, dict)), None)
    if first is None:
        return None
    card_id = _source_card_id(first)
    if card_id is not None:
        return ("card", card_id)
    source = first.get("source-table")
    return ("table", source) if isinstance(source, int) else None


def query_kind(dataset_query: Any) -> str | None:
    """Classify a card's dataset_query, or None when there is no query to walk.

    MBQL 5 wraps native SQL too ({"lib/type": "mbql/query", "stages": [{"lib/type":
    "mbql.stage/native", ...}]}), so nativeness is decided by the first stage. That
    keeps the native-vs-MBQL split -- and therefore coverage -- identical on both shapes.
    """
    if not isinstance(dataset_query, dict):
        return None
    stages = dataset_query.get("stages")
    if dataset_query.get("lib/type") == "mbql/query" or isinstance(stages, list):
        if not isinstance(stages, list) or not stages:
            return None
        return NATIVE_QUERY if is_native_stage(stages[0]) else STAGE_QUERY
    if dataset_query.get("type") == "native":
        return NATIVE_QUERY
    return LEGACY_QUERY if isinstance(dataset_query.get("query"), dict) else None


class _CardWalk(BaseModel):
    """Per-card walk result: direct field consumption, upstream card refs, failures."""

    consumed: dict[int, dict[str, Any]] = Field(default_factory=dict)
    upstream_cards: list[int] = Field(default_factory=list)
    problems: list[dict[str, Any]] = Field(default_factory=list)


def _name_candidates(
    name: str,
    opts: Any,
    context: tuple[str, Any] | None,
    field_ids: set[int],
    table_columns: dict[int, dict[str, int]],
    cards_by_id: dict[int, dict[str, Any]],
    consumed_fields: dict[int, set[int]],
    fields_by_id: dict[int, dict[str, Any]],
    join_aliases: dict[str, Any],
    case_sensitive_tables: set[int],
    case_sensitive_fields: set[int],
) -> tuple[set[int], bool]:
    """Candidate field ids for a by-name ref, plus whether the lookup is exact.

    Keep every candidate until upstream names converge: an early singleton can become
    ambiguous when another upstream ref resolves. Only the caller chooses a unique id.

    join_aliases is the alias map of the ref's own query level (legacy nesting level or
    MBQL 5 stage), not the whole card: another level may reuse an alias for a different
    table.

    exact is True only for deterministic lookups: the ref's join-alias mapped to a
    joined table's metadata, the source table's metadata map, or the upstream card's
    result_metadata. The upstream-card consumed-fields name match is a heuristic ->
    exact=False (rendered as confidence `parsed`). An unmappable join alias remains
    unresolved; no name on the outer table can establish what that alias meant.
    """
    exact = True
    join_alias = opts.get("join-alias") if isinstance(opts, dict) else None
    if join_alias is not None:
        context = join_aliases.get(join_alias)
        # An alias selects its own source, never an outer table with the same
        # column spelling. Unknown aliases stay unresolved instead of guessing.
        if context is None:
            return set(), False
    if context is None:
        return set(), exact
    kind, source_id = context
    candidates: list[int] = []
    if kind == "table":
        key = name if source_id in case_sensitive_tables else name.lower()
        field_id = table_columns.get(source_id, {}).get(key)
        if field_id is not None:
            candidates = [field_id]
    else:
        card = cards_by_id.get(source_id)
        result_metadata = card.get("result_metadata") if isinstance(card, dict) else None
        if isinstance(result_metadata, list):
            for column in result_metadata:
                if not isinstance(column, dict) or column.get("name") != name:
                    continue
                ref = column.get("field_ref")
                # ["aggregation", 0] / ["expression", "name"] are not field refs
                if isinstance(ref, list) and len(ref) >= 2 and ref[0] == "field":
                    target, _ = ref_parts(ref)
                    if isinstance(target, int):
                        candidates.append(target)
        if not candidates and source_id in consumed_fields:
            exact = False
            candidates = sorted(
                {
                    field_id
                    for field_id in consumed_fields[source_id]
                    if (
                        fields_by_id.get(field_id, {}).get("name", "") == name
                        if field_id in case_sensitive_fields
                        else fields_by_id.get(field_id, {}).get("name", "").lower() == name.lower()
                    )
                }
            )
    return set(candidates) & field_ids, exact


def _snippet_index(snippets: list[dict[str, Any]]) -> Snippets:
    """Native-query snippets keyed by casefolded name and by id -- a snippet tag names one
    either way, and older Metabase versions only carry the name."""
    by_name: dict[str, str] = {}
    by_id: dict[int, str] = {}
    for snippet in snippets:
        if not isinstance(snippet, dict) or not isinstance(snippet.get("content"), str):
            continue
        content = snippet["content"]
        if isinstance(snippet.get("name"), str):
            by_name.setdefault(snippet["name"].casefold(), content)
        if isinstance(snippet.get("id"), int):
            by_id[snippet["id"]] = content
    return Snippets(by_name, by_id)


def _record(consumed: dict[int, dict[str, Any]], field_id: int, clause: str, **flags: bool) -> None:
    entry = consumed.setdefault(field_id, {"clauses": set()})
    entry["clauses"].add(clause)
    for flag, value in flags.items():
        if value:
            entry[flag] = True


def _connection_database(*entries: dict[str, Any]) -> str | None:
    """The SQL Server driver's physical database (details.db), never its display name.

    Non-admin API responses may omit details altogether. Conflicting names are just
    as unverifiable as an absent name: the resolver will decline qualified catalogs
    rather than silently assign another Fabric warehouse's fields to this connection.
    """
    names = set()
    for entry in entries:
        details = entry.get("details")
        if isinstance(details, dict) and isinstance(name := details.get("db"), str) and name:
            names.add(name)
    return names.pop() if len(names) == 1 else None


def resolve_metabase(
    payload: MetabasePayload,
    exclude_collections: list[str],
    include_schemas: list[str] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> MetabaseResolution:
    """Build the Metabase side of the graph from raw API payloads.

    Produces:
      * mb_field Nodes (via schema.mb_field_node_id) from database_metadata, carrying
        database/schema/table/column so resolve.bind can match them to dbt models.
      * mb_card / mb_dashboard Nodes (mb_card_node_id / mb_dashboard_node_id) with
        collection_id, creator and archived in properties.
      * `consumed_by` edges (mb_field -> mb_card): walk the card's MBQL over fields,
        breakout, aggregation, filter, expressions, joins[].condition, joins[].fields
        and order-by; every ["field", <id>, opts] resolves through the metadata map,
        confidence exact. Both query shapes are walked -- legacy dataset_query.query
        with nested source-query, and MBQL 5 dataset_query.stages (lib/type
        "mbql/query"), whose refs put the options map in the middle
        (["field", opts, <id-or-name>]), chain stages instead of nesting, pluralize
        `filter`/`condition` and carry join sources in the join's own stages. Clause
        labels are shape-independent; MBQL 5 stages after the first are prefixed
        stage1./stage2./... . By-name string refs resolve exactly through a mapped
        join-alias, the source table's metadata or the upstream card's
        result_metadata; the upstream-card consumed-fields name match (and any ref
        whose join-alias cannot be mapped to its joined table) is a heuristic and
        ships confidence `parsed`. Card-on-card (source-table "card__123", MBQL 5
        source-card, and ["metric", ...] refs to saved metric cards) resolves
        transitively, cycle-guarded with a visited set. Native SQL cards (legacy type
        "native", MBQL 5 first stage mbql.stage/native) resolve through
        resolve.native_sql: template tags are substituted, sqlglot parses the result
        with the connection engine's dialect, and every column landing on a table Metabase knows
        becomes a `consumed_by` edge at confidence `parsed`. A field named by a field
        filter tag is exact -- that is a field id, not a parse. The edges are the same
        shape MBQL produces, so lineage composes through the existing binds_to hop
        (dbt column -> mb_field -> mb_card) with no new edge type. A native card that
        parsed only partly still emits what it resolved, records the rest in
        unresolved_field_refs and carries the physical tables it reads on
        properties.native_tables -- never a dropped card, never a fabricated column.
        Native cards are walked before MBQL cards resolve, so an MBQL card sourcing one
        (card__N) inherits its fields through the same transitive machinery.
      * `appears_on` edges (mb_card -> mb_dashboard) from dashcards, confidence exact.
        A dashboard counts as resolved in coverage only when every non-virtual
        dashcard points at a known in-scope card.

    exclude_collections are glob patterns (e.g. "Personal*") matched against collection
    names and full paths (personal collections also match "Personal*" via
    personal_owner_id); cards/dashboards in excluded collections are skipped entirely
    and count in no total.

    include_schemas (config metabase.include_schemas) limits mb_field/table scope to
    the named schemas, compared case-insensitively; empty/None includes every schema.

    on_progress, when given, is called as on_progress(done, total) after each in-scope
    card is resolved; total is the in-scope card count, fixed for the whole run.

    Pure: payload in, nodes/edges out. No filesystem or network access.
    """
    result = MetabaseResolution()
    # the same index the exclude patterns match on, reused to name where a card
    # lives -- three cards called "Match to Conversation Ratio" are only telling
    # apart by their collection (#122)
    collection_paths = collection_index(payload.collections)
    excluded = collection_ids_matching(payload.collections, exclude_collections)
    included_schemas = {schema.casefold() for schema in include_schemas or []}

    db_names = {
        db.get("id"): str(db.get("name", "")) for db in payload.databases if isinstance(db, dict)
    }
    databases = {db.get("id"): db for db in payload.databases}
    native_dialects = {
        db_id: metabase_dialect(metadata.get("engine") or databases.get(db_id, {}).get("engine"))
        for db_id, metadata in payload.database_metadata.items()
    }
    fields_by_id: dict[int, dict[str, Any]] = {}
    table_columns: dict[int, dict[str, int]] = {}
    case_sensitive_tables: set[int] = set()
    case_sensitive_fields: set[int] = set()
    # per database, the same field map indexed by written table name -- what native SQL
    # resolution needs and MBQL (which has field ids) does not
    native_index: dict[Any, TableIndex] = {}
    for db_id, metadata in payload.database_metadata.items():
        db_name = db_names.get(db_id, str(metadata.get("name", "")))
        index = TableIndex(
            {},
            {},
            {},
            {},
            set(),
            database=_connection_database(metadata, databases.get(db_id, {})),
            case_sensitive=native_dialects[db_id] == "tsql",
        )
        native_index[db_id] = index
        tables = metadata.get("tables")
        for table in tables if isinstance(tables, list) else []:
            if not isinstance(table, dict):
                continue
            if included_schemas and str(table.get("schema", "")).casefold() not in included_schemas:
                continue
            columns: dict[str, int] = {}
            native_columns: dict[str, int] = {}
            fields = table.get("fields")
            for field in fields if isinstance(fields, list) else []:
                if not isinstance(field, dict) or not isinstance(field.get("id"), int):
                    continue
                field_id = field["id"]
                fields_by_id[field_id] = field
                column_name = str(field.get("name", ""))
                columns[column_name if index.case_sensitive else column_name.lower()] = field_id
                native_columns[index.key(column_name)] = field_id
                if index.case_sensitive:
                    case_sensitive_fields.add(field_id)
                properties = {
                    key: field[value]
                    for key, value in (
                        ("semantic_type", "semantic_type"),
                        ("fk_target_field_id", "fk_target_field_id"),
                        ("visibility", "visibility_type"),
                        # the warehouse's own type (NUMBER(38,0)), as opposed to the
                        # base_type abstraction on data_type: what a dbt column bound
                        # to this field inherits when no catalog built it (issue #149)
                        ("database_type", "database_type"),
                    )
                    if field.get(value) is not None
                }
                result.nodes.append(
                    Node(
                        node_id=mb_field_node_id(field_id),
                        node_type=NodeType.MB_FIELD,
                        name=str(field.get("display_name") or column_name),
                        database=db_name,
                        schema_=table.get("schema"),
                        table=table.get("name"),
                        column=column_name,
                        data_type=field.get("base_type"),
                        description=field.get("description"),
                        properties=properties,
                    )
                )
            if isinstance(table.get("id"), int):
                table_id = table["id"]
                table_columns[table_id] = columns
                if index.case_sensitive:
                    case_sensitive_tables.add(table_id)
                schema_name, name = str(table.get("schema") or ""), str(table.get("name") or "")
                index.by_qualified[(index.key(schema_name), index.key(name))] = table_id
                index.by_name.setdefault(index.key(name), []).append(table_id)
                index.location[table_id] = (schema_name, name)
                index.columns[table_id] = native_columns
                index.field_ids.update(native_columns.values())
    field_ids = set(fields_by_id)

    cards_in_scope: list[dict[str, Any]] = []
    cards_by_id: dict[int, dict[str, Any]] = {}
    for card in payload.cards:
        if not isinstance(card, dict) or not isinstance(card.get("id"), int):
            continue
        if card.get("collection_id") in excluded:
            continue
        cards_in_scope.append(card)
        cards_by_id[card["id"]] = card

    snippets = _snippet_index(payload.snippets)

    walks: dict[int, _CardWalk] = {}
    kinds: dict[int, str | None] = {}
    natives: dict[int, NativeResolution] = {}
    deferred: list[tuple[int, Ref]] = []
    for card in cards_in_scope:
        card_id = card["id"]
        dataset_query = card.get("dataset_query")
        kind = query_kind(dataset_query)
        kinds[card_id] = kind
        walk = _CardWalk()
        refs: list[Ref] = []
        if kind == LEGACY_QUERY:
            query = dataset_query["query"]
            _walk_query(query, "", refs, walk.upstream_cards)
        elif kind == STAGE_QUERY:
            stages = dataset_query["stages"]
            _walk_stages(stages, "", refs, walk.upstream_cards)
        elif kind == NATIVE_QUERY:
            # the native SQL sits on dataset_query.native (legacy) or on the first stage
            # (MBQL 5); both shapes carry their template tags beside it
            stages = dataset_query.get("stages")
            source = stages[0] if isinstance(stages, list) and stages else dataset_query
            sql, template_tags = native_text(source)
            native = resolve_native_sql(
                sql,
                template_tags,
                snippets,
                native_index.get(dataset_query.get("database")),
                dialect=native_dialects.get(dataset_query.get("database"), "snowflake"),
            )
            natives[card_id] = native
            walk.upstream_cards.extend(native.upstream_cards)
            walk.problems.extend({"card_id": card_id, **problem} for problem in native.problems)
            for field in native.fields:
                walk.consumed.setdefault(
                    field.field_id, {"clauses": set(), "parsed": not field.exact}
                )
            walks[card_id] = walk
            continue
        else:
            continue
        for ref in refs:
            if isinstance(ref.target, int):
                if ref.target in field_ids:
                    _record(
                        walk.consumed, ref.target, ref.clause, implicit_join=ref.is_source_field
                    )
                else:
                    walk.problems.append(
                        {"card_id": card_id, "ref": ref.raw, "reason": "unknown field id"}
                    )
            elif isinstance(ref.target, str):
                deferred.append((card_id, ref))
            else:
                walk.problems.append(
                    {"card_id": card_id, "ref": ref.raw, "reason": "malformed ref"}
                )
        walks[card_id] = walk

    # Candidate sets only grow, so even cycles terminate and payload order cannot
    # turn a temporarily unique name into an exact-looking guess. Include inherited
    # fields so a saved question that simply passes another question through works.
    possible_fields = {card_id: set(walk.consumed) for card_id, walk in walks.items()}

    def candidates(ref: Ref) -> tuple[set[int], bool]:
        return _name_candidates(
            ref.target,
            ref.opts,
            ref.context,
            field_ids,
            table_columns,
            cards_by_id,
            possible_fields,
            fields_by_id,
            ref.join_aliases,
            case_sensitive_tables,
            case_sensitive_fields,
        )

    refs_by_card: dict[int, list[Ref]] = {}
    for card_id, ref in deferred:
        refs_by_card.setdefault(card_id, []).append(ref)
    dependents: dict[int, set[int]] = {}
    for card_id, walk in walks.items():
        for upstream_id in walk.upstream_cards:
            dependents.setdefault(upstream_id, set()).add(card_id)

    pending = deque(walks)
    queued = set(walks)
    while pending:
        card_id = pending.popleft()
        queued.remove(card_id)
        known = possible_fields[card_id]
        before = len(known)
        for upstream_id in walks[card_id].upstream_cards:
            known.update(possible_fields.get(upstream_id, ()))
        for ref in refs_by_card.get(card_id, ()):
            resolved, _ = candidates(ref)
            known.update(resolved)
        if len(known) != before:
            for dependent in sorted(dependents.get(card_id, ())):
                if dependent not in queued:
                    pending.append(dependent)
                    queued.add(dependent)

    for card_id, ref in deferred:
        resolved, exact = candidates(ref)
        if len(resolved) == 1:
            _record(
                walks[card_id].consumed,
                next(iter(resolved)),
                ref.clause,
                implicit_join=ref.is_source_field,
                by_name=True,
                parsed=not exact,
            )
        else:
            walks[card_id].problems.append(
                {"card_id": card_id, "ref": ref.raw, "reason": "unresolvable field name"}
            )

    # Carry confidence with each inherited field. Direct refs keep their own evidence;
    # inherited refs stay parsed if any contributing upstream path was parsed. These
    # finite maps grow monotonically (absent -> exact -> parsed), including in cycles.
    transitive = {
        card_id: {
            field_id: Confidence.PARSED if entry.get("parsed") else Confidence.EXACT
            for field_id, entry in walk.consumed.items()
        }
        for card_id, walk in walks.items()
    }
    pending = deque(walks)
    queued = set(walks)
    while pending:
        card_id = pending.popleft()
        queued.remove(card_id)
        walk = walks[card_id]
        changed = False
        for upstream_id in walk.upstream_cards:
            for field_id, confidence in transitive.get(upstream_id, {}).items():
                if field_id in walk.consumed:
                    continue
                previous = transitive[card_id].get(field_id)
                if previous is None or (
                    previous is Confidence.EXACT and confidence is Confidence.PARSED
                ):
                    transitive[card_id][field_id] = confidence
                    changed = True
        if changed:
            for dependent in sorted(dependents.get(card_id, ())):
                if dependent not in queued:
                    pending.append(dependent)
                    queued.add(dependent)

    def _resolve_card(card: dict[str, Any]) -> None:
        card_id = card["id"]
        card_node_id = mb_card_node_id(card_id)
        dataset_query = card.get("dataset_query")
        kind = kinds.get(card_id)
        native = natives.get(card_id)
        declared = dataset_query.get("type") if isinstance(dataset_query, dict) else None
        query_type = _QUERY_TYPES.get(kind, declared)
        creator = card.get("creator")
        creator_name = (
            creator.get("common_name") or creator.get("email")
            if isinstance(creator, dict)
            else card.get("creator_id")
        )
        properties: dict[str, Any] = {
            "archived": bool(card.get("archived", False)),
            "collection_id": card.get("collection_id"),
            "creator": creator_name,
            "display": card.get("display"),
            "query_type": query_type,
        }
        collection_path = _collection_path_of(collection_paths, card.get("collection_id"))
        if collection_path:
            properties["collection_path"] = collection_path
        # the table-level degrade: a native card whose columns did not fully resolve still
        # says which physical tables it reads, which the column edges no longer cover
        if native is not None and native.problems and native.tables:
            properties["native_tables"] = native.tables
        result.nodes.append(
            Node(
                node_id=card_node_id,
                node_type=NodeType.MB_CARD,
                name=str(card.get("name", "")),
                description=card.get("description"),
                properties=properties,
            )
        )

        if kind == NATIVE_QUERY:
            result.native_cards_total += 1
        else:
            result.mbql_cards_total += 1
        walk = walks.get(card_id)
        if walk is None:
            result.unresolved_cards.append(card_id)
            result.unresolved_field_refs.append(
                {"card_id": card_id, "ref": None, "reason": "no MBQL query in dataset_query"}
            )
            return

        if native is not None:
            for field in native.fields:
                result.edges.append(
                    Edge(
                        from_=mb_field_node_id(field.field_id),
                        to=card_node_id,
                        edge_type=EdgeType.CONSUMED_BY,
                        confidence=Confidence.EXACT if field.exact else Confidence.PARSED,
                        evidence=field.evidence,
                    )
                )
        else:
            for field_id in sorted(walk.consumed):
                entry = walk.consumed[field_id]
                evidence: dict[str, Any] = {"clauses": sorted(entry["clauses"])}
                for flag in ("implicit_join", "by_name"):
                    if entry.get(flag):
                        evidence[flag] = True
                result.edges.append(
                    Edge(
                        from_=mb_field_node_id(field_id),
                        to=card_node_id,
                        edge_type=EdgeType.CONSUMED_BY,
                        confidence=Confidence.PARSED if entry.get("parsed") else Confidence.EXACT,
                        evidence=evidence,
                    )
                )

        problems = list(walk.problems)
        emitted = set(walk.consumed)
        for upstream_id in sorted(set(walk.upstream_cards)):
            if upstream_id not in walks:
                reason = (
                    "referenced card has no query stitch could walk"
                    if upstream_id in cards_by_id
                    else "referenced card missing or excluded"
                )
                problems.append(
                    {"card_id": card_id, "ref": f"card__{upstream_id}", "reason": reason}
                )
                continue
            upstream_fields = transitive[upstream_id]
            for field_id in sorted(upstream_fields.keys() - emitted):
                emitted.add(field_id)
                result.edges.append(
                    Edge(
                        from_=mb_field_node_id(field_id),
                        to=card_node_id,
                        edge_type=EdgeType.CONSUMED_BY,
                        confidence=transitive[card_id][field_id],
                        evidence={"via": f"card__{upstream_id}"},
                    )
                )

        if problems:
            result.unresolved_cards.append(card_id)
            result.unresolved_field_refs.extend(problems)
        elif kind == NATIVE_QUERY:
            result.native_cards_resolved += 1
        else:
            result.mbql_cards_resolved += 1

    for done, card in enumerate(cards_in_scope, start=1):
        _resolve_card(card)
        if on_progress is not None:
            on_progress(done, len(cards_in_scope))

    card_node_ids = {mb_card_node_id(card["id"]) for card in cards_in_scope}
    for dashboard in payload.dashboards:
        if not isinstance(dashboard, dict) or not isinstance(dashboard.get("id"), int):
            continue
        if dashboard.get("collection_id") in excluded:
            continue
        result.dashboards_total += 1
        dash_node_id = mb_dashboard_node_id(dashboard["id"])
        result.nodes.append(
            Node(
                node_id=dash_node_id,
                node_type=NodeType.MB_DASHBOARD,
                name=str(dashboard.get("name", "")),
                description=dashboard.get("description"),
                properties={
                    "collection_id": dashboard.get("collection_id"),
                    "archived": bool(dashboard.get("archived", False)),
                },
            )
        )
        dashcards = dashboard.get("dashcards")
        if not isinstance(dashcards, list):
            dashcards = dashboard.get("ordered_cards")
        seen: set[int] = set()
        all_cards_known = isinstance(dashcards, list)
        for dashcard in dashcards if isinstance(dashcards, list) else []:
            if not isinstance(dashcard, dict):
                continue
            card_id = dashcard.get("card_id")
            if card_id is None:
                continue  # virtual dashcard (text/heading)
            if not isinstance(card_id, int) or card_id in seen:
                all_cards_known = all_cards_known and isinstance(card_id, int)
                continue
            seen.add(card_id)
            if mb_card_node_id(card_id) not in card_node_ids:
                all_cards_known = False
                continue
            result.edges.append(
                Edge(
                    from_=mb_card_node_id(card_id),
                    to=dash_node_id,
                    edge_type=EdgeType.APPEARS_ON,
                    confidence=Confidence.EXACT,
                    evidence={"dashcard_id": dashcard.get("id")},
                )
            )
        if all_cards_known:
            result.dashboards += 1

    return result
