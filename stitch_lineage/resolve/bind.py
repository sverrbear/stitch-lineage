"""Bind Metabase tables/fields to dbt models/columns (SPEC.md section 7.5)."""

from collections.abc import Sequence
from fnmatch import fnmatchcase

from pydantic import BaseModel, Field

from stitch_lineage.graph.schema import (
    Confidence,
    Edge,
    EdgeType,
    Node,
    NodeType,
)


class BindResult(BaseModel):
    """Output of bind: binds_to edges plus binding coverage counters.

    Coverage fields map 1:1 onto graph.schema.Coverage; the CLI copies them over.
    case_mismatch_count backs the case-only-mismatch warning line.
    unverified_field_count counts mb fields whose table bound to a dbt relation that
    supplied no column inventory -- those bindings are skipped, never fabricated.
    models_excluded counts models kept out of the denominator entirely (see `bind`).
    """

    edges: list[Edge] = Field(default_factory=list)
    models_bound: int = 0
    models_total: int = 0
    models_excluded: int = 0
    unbound_models: list[str] = Field(default_factory=list)
    case_mismatch_count: int = 0
    unverified_field_count: int = 0


def _fold(value: str | None) -> str:
    return (value or "").casefold()


def _squash(value: str | None) -> str:
    return _fold(value).replace("_", "")


def _is_excluded(node: Node, packages: frozenset[str], patterns: Sequence[str]) -> bool:
    """Is this model outside the bind denominator? Package match, then name glob.

    Both sides are casefolded: dbt package and model names are case-insensitive in
    practice, and a config that only works in lowercase is a config that looks broken.
    """
    package = node.properties.get("package")
    if isinstance(package, str) and _fold(package) in packages:
        return True
    name = _fold(node.name)
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def bind(
    dbt_nodes: list[Node],
    mb_field_nodes: list[Node],
    database_map: list[tuple[str, str] | tuple[str, str, str]],
    exclude_packages: Sequence[str] = (),
    exclude_models: Sequence[str] = (),
) -> BindResult:
    """Produce `binds_to` edges (dbt column -> mb_field).

    dbt_nodes are the source/model Nodes from resolve_dbt plus their column Nodes,
    which gate every binding: an edge is only emitted for a column that exists on the
    dbt side. A bound relation with no column Nodes at all (absent from catalog AND
    no manifest columns) binds nothing -- its fields are skipped and counted in
    unverified_field_count instead of fabricating exact edges to unverified columns.
    mb_field_nodes are the mb_field Nodes from resolve_metabase (database = Metabase
    display name, schema/table/column physical names); database_map is
    [(metabase_display_name, dbt_database), ...] from config metabase.databases,
    optionally extended with a per-database table_prefix as a third element.

    Match (database, schema, table, column) case-insensitively, honouring the model's
    physical table (Node.table, set from alias). Exact match -> confidence exact; a
    case-only difference stays exact with evidence {"case_mismatch": true} and counts
    toward case_mismatch_count. When the mb column differs from a dbt column only by
    underscores/case -> confidence fuzzy with evidence; ambiguous or missing columns
    bind nothing. Fabric physical identifiers instead require exact case, with no
    fuzzy fallback. Never binds across tables. Traps handled explicitly: Snowflake
    uppercase unquoted identifiers, Metabase display name != dbt database name (the
    map), multiple Metabase connections to one warehouse (multiple map entries).

    table_prefix handles dev-target artifacts pointed at a prod Metabase: a prefix
    present on dbt physical table names (sis_fct_matches) but absent in the BI
    database (fct_matches). It is stripped from the DBT side only -- never from the
    Metabase side -- case-insensitively and anchored at the start of the table name,
    and only when no un-stripped table matches first. Edges bound this way keep
    their confidence but record evidence {"table_prefix_stripped": "<prefix>"}.

    models_total counts dbt model nodes (sources bind but are not counted);
    models_bound those whose (db, schema, table) appears on the Metabase side;
    unbound_models the remaining unique_ids, sorted.

    exclude_packages (dbt package names) and exclude_models (fnmatch globs on the
    dbt model name), both from stitch.yml's metabase section, keep models OUT of
    that denominator: an excluded model counts toward neither models_total nor
    models_bound nor unbound_models, only models_excluded. This is what makes
    "unbound" mean "we expected to find this in Metabase and did not" instead of
    lumping in a monitoring package's 30 internal tables nobody ever charts.
    Exclusion is a counting rule only -- an excluded model that IS in Metabase
    still gets its binds_to edges, because that lineage is real either way.

    Pure: nodes in, edges out. No filesystem or network access.
    """
    excluded_packages = frozenset(_fold(name) for name in exclude_packages)
    excluded_patterns = [_fold(pattern) for pattern in exclude_models]
    mappings: dict[str, tuple[str, str]] = {}
    for entry in database_map:
        prefix = entry[2] if len(entry) > 2 else ""
        mappings[_fold(entry[0])] = (entry[1], prefix or "")

    relations: dict[tuple[str, str, str], Node] = {}
    fabric_relations: dict[tuple[str, str, str], list[Node]] = {}
    fabric_columns: dict[str, dict[str, list[Node]]] = {}
    columns_by_model: dict[str, dict[str, Node]] = {}
    model_ids: list[str] = []
    excluded: set[str] = set()

    for node in dbt_nodes:
        if node.node_type in (NodeType.MODEL, NodeType.SOURCE):
            if node.node_type is NodeType.MODEL and node.node_id not in model_ids:
                model_ids.append(node.node_id)
                if _is_excluded(node, excluded_packages, excluded_patterns):
                    excluded.add(node.node_id)
            if node.properties.get("warehouse") == "fabric":
                key = (node.database or "", node.schema_ or "", node.table or node.name)
                fabric_relations.setdefault(key, []).append(node)
            else:
                key = (_fold(node.database), _fold(node.schema_), _fold(node.table or node.name))
                relations.setdefault(key, node)
        elif node.node_type is NodeType.COLUMN and "::" in node.node_id:
            owner = node.node_id.rpartition("::")[0]
            columns_by_model.setdefault(owner, {})[_fold(node.column or node.name)] = node
            spelling = node.properties.get("warehouse_name") or node.column or node.name
            fabric_columns.setdefault(owner, {}).setdefault(spelling, []).append(node)

    edges: list[Edge] = []
    bound: set[str] = set()
    case_mismatches = 0
    unverified = 0

    for field in mb_field_nodes:
        mapping = mappings.get(_fold(field.database))
        if mapping is None or not field.table or not field.column:
            continue
        dbt_database, table_prefix = mapping
        db_schema = (_fold(dbt_database), _fold(field.schema_))
        exact_db_schema = (dbt_database, field.schema_ or "")
        fabric_matches = fabric_relations.get((*exact_db_schema, field.table), [])
        rel = relations.get((*db_schema, _fold(field.table)))
        stripped_prefix = None
        if not fabric_matches and rel is None and table_prefix:
            fabric_matches = fabric_relations.get(
                (*exact_db_schema, table_prefix + field.table), []
            )
            rel = relations.get((*db_schema, _fold(table_prefix) + _fold(field.table)))
            if rel is not None or fabric_matches:
                stripped_prefix = table_prefix
        # A Fabric physical relation is only identified by its exact spelling;
        # even a unique folded candidate may represent a completely different table.
        if fabric_matches:
            if len(fabric_matches) != 1 or rel is not None:
                continue
            rel = fabric_matches[0]
        if rel is None:
            continue
        if rel.node_type is NodeType.MODEL:
            bound.add(rel.node_id)

        dbt_table = rel.table or rel.name
        if stripped_prefix:
            dbt_table = dbt_table[len(stripped_prefix) :]
        case_mismatch = (
            (rel.database or "") != dbt_database
            or (rel.schema_ or "") != (field.schema_ or "")
            or dbt_table != field.table
        )
        confidence = Confidence.EXACT
        evidence: dict[str, object] = {}
        if stripped_prefix:
            evidence["table_prefix_stripped"] = stripped_prefix
        model_columns = columns_by_model.get(rel.node_id)

        if rel.properties.get("warehouse") == "fabric":
            candidates = fabric_columns.get(rel.node_id, {}).get(field.column, [])
            if len(candidates) != 1:
                # Do not fall back to case-folded or underscore matches in the
                # case-sensitive warehouse. The field's exact endpoint is unknown.
                unverified += 1
                continue
            from_id = candidates[0].node_id
            edges.append(
                Edge(
                    from_=from_id,
                    to=field.node_id,
                    edge_type=EdgeType.BINDS_TO,
                    confidence=Confidence.EXACT,
                    evidence=evidence,
                )
            )
            continue

        if model_columns is None:
            # no column inventory to verify against -- never fabricate an exact edge
            unverified += 1
            continue
        exact_col = model_columns.get(_fold(field.column))
        if exact_col is not None:
            from_id = exact_col.node_id
            # column Nodes are named the dbt way, so the comparison that means anything
            # here is warehouse spelling vs warehouse spelling -- otherwise every
            # Snowflake column would read as a mismatch
            dbt_column = (
                exact_col.properties.get("warehouse_name") or exact_col.column or exact_col.name
            )
            if dbt_column != field.column:
                case_mismatch = True
        else:
            squashed = _squash(field.column)
            candidates = [c for k, c in model_columns.items() if _squash(k) == squashed]
            if len(candidates) != 1:
                continue
            fuzzy_col = candidates[0]
            from_id = fuzzy_col.node_id
            confidence = Confidence.FUZZY
            evidence.update(
                {
                    "dbt_column": fuzzy_col.column or fuzzy_col.name,
                    "mb_column": field.column,
                    "match": "underscore_case_fold",
                }
            )

        if confidence is Confidence.EXACT and case_mismatch:
            evidence["case_mismatch"] = True
            case_mismatches += 1

        edges.append(
            Edge(
                from_=from_id,
                to=field.node_id,
                edge_type=EdgeType.BINDS_TO,
                confidence=confidence,
                evidence=evidence,
            )
        )

    return BindResult(
        edges=edges,
        models_bound=len(bound - excluded),
        models_total=len(model_ids) - len(excluded),
        models_excluded=len(excluded),
        unbound_models=sorted(uid for uid in model_ids if uid not in bound and uid not in excluded),
        case_mismatch_count=case_mismatches,
        unverified_field_count=unverified,
    )
