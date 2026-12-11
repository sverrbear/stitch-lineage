"""Pure resolution of Power BI scanner metadata. No visual-level query claims."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from stitch_lineage.graph.schema import Confidence, Edge, EdgeType, Node, NodeType
from stitch_lineage.payloads import PowerBIDatabaseMapping, PowerBITableMapping

# Match only an entire, untransformed SQL navigation query. More complicated M,
# native SQL, shared queries, and calculated columns need a reviewed mapping.
_DIRECT_SQL = re.compile(
    r'\s*let\s+(?P<src>(?:\w+|#\"[^\"]+\"))\s*=\s*Sql\.Database\(\s*"(?P<server>[^"]+)"\s*,'
    r'\s*"(?P<database>[^"]+)"\s*\)\s*,\s*(?P<step>(?:\w+|#\"[^\"]+\"))\s*=\s*(?P=src)'
    r'\s*\{\s*\[\s*Schema\s*=\s*"(?P<schema>[^"]+)"\s*,\s*Item\s*=\s*"(?P<table>[^"]+)"'
    r"\s*\]\s*\}\s*\[Data\]\s*in\s+(?P=step)\s*"
)


def _items(obj: dict, key: str) -> list[dict]:
    value = obj.get(key)
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _id(kind: NodeType, value: str) -> str:
    return f"{kind.value}::{value.casefold()}"


def _field_id(dataset: str, table: str, column: str) -> str:
    key = json.dumps([dataset.casefold(), table.casefold(), column.casefold()])
    return _id(NodeType.PBI_FIELD, hashlib.sha256(key.encode()).hexdigest()[:32])


def _reference_ids(items: list[dict], key: str) -> list[str]:
    """Keep normalized dependency identities, never raw scanner documents."""
    return sorted(
        {value.casefold() for item in items if isinstance(value := item.get(key), str) and value}
    )


def _model_scan_gaps(dataset: dict, tables: list[dict], upstream: list[dict]) -> list[str]:
    gaps = []
    if "upstreamDatasets" in dataset and not isinstance(dataset["upstreamDatasets"], list):
        gaps.append("upstream semantic model metadata unavailable")
    elif any(
        not isinstance(item.get("targetDatasetId"), str) or not item["targetDatasetId"]
        for item in upstream
    ) or (
        isinstance(dataset.get("upstreamDatasets"), list)
        and len(upstream) != len(dataset["upstreamDatasets"])
    ):
        gaps.append("upstream semantic model reference incomplete")
    if isinstance(dataset.get("tables"), list) and len(tables) != len(dataset["tables"]):
        gaps.append("semantic model table metadata incomplete")
    for table in tables:
        name = table.get("name")
        if not isinstance(name, str) or not name:
            gaps.append("semantic model table name missing")
        elif not isinstance(table.get("columns"), list):
            gaps.append(f"{name}: column schema missing")
        elif any(
            not isinstance(col, dict) or not isinstance(col.get("name"), str) or not col["name"]
            for col in table["columns"]
        ):
            gaps.append(f"{name}: column schema incomplete")
    return sorted(set(gaps))


def _relation(table: dict) -> dict[str, str] | None:
    sources = _items(table, "source")
    if len(sources) != 1:
        return None
    match = _DIRECT_SQL.fullmatch(str(sources[0].get("expression", "")))
    if not match:
        return None
    return {key: match[key] for key in ("server", "database", "schema", "table")}


@dataclass
class PowerBIResult:
    nodes: list[Node]
    edges: list[Edge]
    coverage: dict[str, Any]


def resolve_powerbi(workspaces: list[dict]) -> tuple[list[Node], list[Edge]]:
    """Normalize scanner results, stripping raw expressions and other sensitive metadata."""
    nodes: dict[str, Node] = {}
    pending: list[Edge] = []

    def edge(source: str, target: str, kind: EdgeType, confidence: Confidence, reason: str):
        pending.append(
            Edge(
                from_=source,
                to=target,
                edge_type=kind,
                confidence=confidence,
                evidence={"powerbi": reason},
            )
        )

    for workspace in workspaces:
        context = {"workspace_id": workspace["id"], "workspace_name": workspace.get("name", "")}
        for dataset in _items(workspace, "datasets"):
            if not dataset.get("id"):
                continue
            ds = str(dataset["id"])
            ds_id = _id(NodeType.PBI_DATASET, ds)
            upstream = _items(dataset, "upstreamDatasets")
            upstream_ids = _reference_ids(upstream, "targetDatasetId")
            tables = _items(dataset, "tables")
            nodes[ds_id] = Node(
                node_id=ds_id,
                node_type=NodeType.PBI_DATASET,
                name=dataset.get("name") or ds,
                description=dataset.get("description"),
                properties={
                    **context,
                    "dataset_id": ds,
                    "schema_available": bool(tables),
                    "schema_stale": bool(dataset.get("schemaMayNotBeUpToDate")),
                    "schema_retrieval_failed": bool(dataset.get("schemaRetrievalError")),
                    "upstream_dataset_ids": upstream_ids,
                    "scan_gaps": _model_scan_gaps(dataset, tables, upstream),
                },
            )
            for upstream_id in upstream_ids:
                edge(
                    _id(NodeType.PBI_DATASET, upstream_id),
                    ds_id,
                    EdgeType.CONSUMED_BY,
                    Confidence.INFERRED,
                    "upstream semantic model; individual fields unknown",
                )
            for table in tables:
                name = table.get("name")
                if not isinstance(name, str) or not name:
                    continue
                relation = _relation(table)
                for column in _items(table, "columns"):
                    col = column.get("name")
                    if not isinstance(col, str) or not col:
                        continue
                    field_id = _field_id(ds, name, col)
                    nodes[field_id] = Node(
                        node_id=field_id,
                        node_type=NodeType.PBI_FIELD,
                        name=col,
                        table=name,
                        column=col,
                        data_type=column.get("dataType"),
                        properties={
                            **context,
                            "dataset_id": ds,
                            "dataset_name": nodes[ds_id].name,
                            "source_relation": relation,
                            "hidden": bool(column.get("isHidden")),
                        },
                    )
                    edge(
                        field_id,
                        ds_id,
                        EdgeType.CONSUMED_BY,
                        Confidence.EXACT,
                        "semantic model column",
                    )
        for report in _items(workspace, "reports"):
            if not report.get("id"):
                continue
            rid = _id(NodeType.PBI_REPORT, report["id"])
            dataset_id = report.get("datasetId")
            if not isinstance(dataset_id, str) or not dataset_id:
                dataset_id = None
            nodes[rid] = Node(
                node_id=rid,
                node_type=NodeType.PBI_REPORT,
                name=report.get("name") or rid,
                properties={
                    **context,
                    "report_id": report["id"],
                    "dataset_id": dataset_id,
                },
            )
            if dataset_id:
                edge(
                    _id(NodeType.PBI_DATASET, dataset_id),
                    rid,
                    EdgeType.CONSUMED_BY,
                    Confidence.INFERRED,
                    "report uses model; individual visual fields unknown",
                )
        for dash in _items(workspace, "dashboards"):
            if not dash.get("id"):
                continue
            did = _id(NodeType.PBI_DASHBOARD, dash["id"])
            tiles = _items(dash, "tiles")
            # Keep distinct reference IDs even when their targets were not scanned.
            # The graph stores only edges with real endpoints, so offline builds
            # need these IDs to recompute the same coverage gaps.
            report_ids = _reference_ids(tiles, "reportId")
            dataset_ids = _reference_ids(tiles, "datasetId")
            tile_metadata_available = (
                isinstance(dash.get("tiles"), list)
                and len(tiles) == len(dash["tiles"])
                and all(
                    tile.get(key) is None or isinstance(tile[key], str)
                    for tile in tiles
                    for key in ("reportId", "datasetId")
                )
            )
            nodes[did] = Node(
                node_id=did,
                node_type=NodeType.PBI_DASHBOARD,
                name=dash.get("displayName") or did,
                properties={
                    **context,
                    "dashboard_id": dash["id"],
                    "tile_metadata_available": tile_metadata_available,
                    "tile_report_ids": report_ids,
                    "tile_dataset_ids": dataset_ids,
                },
            )
            for report_id in report_ids:
                edge(
                    _id(NodeType.PBI_REPORT, report_id),
                    did,
                    EdgeType.APPEARS_ON,
                    Confidence.EXACT,
                    "dashboard tile report",
                )
            for dataset_id in dataset_ids:
                edge(
                    _id(NodeType.PBI_DATASET, dataset_id),
                    did,
                    EdgeType.CONSUMED_BY,
                    Confidence.INFERRED,
                    "dashboard tile model; individual fields unknown",
                )
    edges = {(e.from_, e.to, e.edge_type): e for e in pending if e.from_ in nodes and e.to in nodes}
    return sorted(nodes.values(), key=lambda n: n.node_id), sorted(
        edges.values(), key=lambda e: (e.from_, e.to, e.edge_type)
    )


def _physical_equal(owner: Node, value: str, expected: str) -> bool:
    # Fabric Warehouse may distinguish case-only identifiers. Use exact spelling
    # for Fabric dbt nodes, retaining legacy case-folding for other warehouses.
    if owner.properties.get("warehouse") == "fabric":
        return value == expected
    return value.casefold() == expected.casefold()


def bind_powerbi(
    dbt_nodes: list[Node],
    nodes: list[Node],
    edges: list[Edge],
    databases: list[PowerBIDatabaseMapping],
    tables: list[PowerBITableMapping],
) -> PowerBIResult:
    """Bind reviewed mappings or inferred name matches when explicitly opted in."""
    owners = {n.node_id: n for n in dbt_nodes if n.node_type in (NodeType.MODEL, NodeType.SOURCE)}
    relations = defaultdict(list)
    columns = defaultdict(list)
    for node in owners.values():
        if node.database and node.schema_ and node.table:
            relations[(node.database.casefold(), node.schema_.casefold())].append(node)
    for node in dbt_nodes:
        if node.node_type is NodeType.COLUMN:
            columns[node.node_id.rpartition("::")[0]].append(node)
    mappings = {(m.dataset_id.casefold(), m.table.casefold()): m for m in tables}
    binding_edges = []
    unresolved = []
    node_ids = {n.node_id for n in nodes}
    datasets = {n.node_id: n for n in nodes if n.node_type is NodeType.PBI_DATASET}
    for dataset in datasets.values():
        props = dataset.properties
        if (
            not props.get("schema_available")
            or props.get("schema_stale")
            or props.get("schema_retrieval_failed")
        ):
            unresolved.append(f"{dataset.name}: semantic model schema missing or stale")
        for gap in props.get("scan_gaps", []):
            unresolved.append(f"{dataset.name}: {gap}")
        if "upstream_dataset_ids" not in props:
            unresolved.append(
                f"{dataset.name}: upstream semantic model metadata unavailable; rescan workspace"
            )
        for upstream_id in props.get("upstream_dataset_ids", []):
            if _id(NodeType.PBI_DATASET, upstream_id) not in node_ids:
                unresolved.append(
                    f"{dataset.name}: upstream semantic model {upstream_id} not in scan"
                )
    for report in (n for n in nodes if n.node_type is NodeType.PBI_REPORT):
        ds = report.properties.get("dataset_id")
        if not ds or _id(NodeType.PBI_DATASET, ds) not in node_ids:
            unresolved.append(f"{report.name}: semantic model not in scan")
    for dash in (n for n in nodes if n.node_type is NodeType.PBI_DASHBOARD):
        props = dash.properties
        workspace = props.get("workspace_name") or props.get("workspace_id") or "Unknown workspace"
        label = f"{workspace} / {dash.name} ({props.get('dashboard_id') or dash.node_id})"
        if not props.get("tile_metadata_available"):
            # Missing metadata is distinct from an empty dashboard, or one with
            # only text/image tiles. Older normalized graphs also lack this flag.
            unresolved.append(f"{label}: dashboard tile metadata unavailable; rescan workspace")
        for prop, kind, description in (
            ("tile_report_ids", NodeType.PBI_REPORT, "report"),
            ("tile_dataset_ids", NodeType.PBI_DATASET, "semantic model"),
        ):
            for target in props.get(prop, []):
                if _id(kind, target) not in node_ids:
                    unresolved.append(f"{label}: dashboard tile {description} {target} not in scan")
    fields = [n for n in nodes if n.node_type is NodeType.PBI_FIELD]
    field_tables = {(n.properties["dataset_id"].casefold(), n.table.casefold()) for n in fields}
    for key in mappings.keys() - field_tables:
        unresolved.append(f"Configured mapping {key[0]} / {key[1]}: table schema not in scan")
    for field in fields:
        key = (field.properties["dataset_id"].casefold(), field.table.casefold())
        mapping = mappings.get(key)
        candidates = []
        wanted = field.name
        if mapping:
            if mapping.dbt_model in owners:
                candidates = [owners[mapping.dbt_model]]
            if mapping.columns:
                wanted = next(
                    (v for k, v in mapping.columns.items() if k.casefold() == wanted.casefold()), ""
                )
        elif relation := field.properties.get("source_relation"):
            matches = set()
            opted_in = set()
            for db in databases:
                if (db.server.casefold(), db.database.casefold()) != (
                    relation["server"].casefold(),
                    relation["database"].casefold(),
                ):
                    continue
                for owner in relations[(db.dbt_database.casefold(), relation["schema"].casefold())]:
                    assert owner.database and owner.schema_ and owner.table
                    if (
                        not _physical_equal(owner, db.database, relation["database"])
                        or not _physical_equal(owner, owner.database, db.dbt_database)
                        or not _physical_equal(owner, owner.schema_, relation["schema"])
                    ):
                        continue
                    table = owner.table
                    prefix = db.table_prefix
                    if prefix and _physical_equal(owner, table[: len(prefix)], prefix):
                        table = table[len(prefix) :]
                    if _physical_equal(owner, table, relation["table"]):
                        matches.add(owner.node_id)
                        if db.assume_name_preserving_columns:
                            opted_in.add(owner.node_id)
            if len(matches) == 1 and not opted_in:
                unresolved.append(
                    f"{field.properties['dataset_name']} / {field.table}[{field.name}]: "
                    "physical column identity unverified; configure a reviewed column mapping "
                    "or opt in to name-preserving columns"
                )
                continue
            dataset = datasets.get(_id(NodeType.PBI_DATASET, field.properties["dataset_id"]))
            if dataset and (
                dataset.properties.get("schema_stale")
                or dataset.properties.get("schema_retrieval_failed")
            ):
                unresolved.append(
                    f"{field.properties['dataset_name']} / {field.table}[{field.name}]: "
                    "cannot infer physical column binding from stale semantic model schema"
                )
                continue
            if len(matches) == 1 and matches == opted_in:
                candidates = [owners[mid] for mid in matches]
        matches = (
            [
                node
                for owner in candidates
                for node in columns[owner.node_id]
                if _physical_equal(owner, node.column or node.name, wanted)
            ]
            if len(candidates) == 1
            else []
        )
        if len(matches) != 1:
            unresolved.append(
                f"{field.properties['dataset_name']} / {field.table}[{field.name}]: "
                "no unique dbt binding"
            )
            continue
        binding_edges.append(
            Edge(
                from_=matches[0].node_id,
                to=field.node_id,
                edge_type=EdgeType.BINDS_TO,
                confidence=Confidence.DECLARED if mapping else Confidence.INFERRED,
                evidence={
                    "powerbi": "configured mapping"
                    if mapping
                    else "direct SQL table navigation; explicitly assumed name-preserving columns"
                },
            )
        )
    return PowerBIResult(
        nodes,
        [*edges, *binding_edges],
        {
            "powerbi_datasets": sum(n.node_type is NodeType.PBI_DATASET for n in nodes),
            "powerbi_reports": sum(n.node_type is NodeType.PBI_REPORT for n in nodes),
            "powerbi_dashboards": sum(n.node_type is NodeType.PBI_DASHBOARD for n in nodes),
            "powerbi_fields": len(fields),
            "powerbi_fields_bound": len(binding_edges),
            "powerbi_unresolved": sorted(set(unresolved)),
        },
    )
