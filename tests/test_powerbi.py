"""Synthetic Power BI metadata, with no tenant or network required."""

import json
import shutil
from pathlib import Path

import pytest
import responses
from typer.testing import CliRunner

from stitch_lineage.cli import app
from stitch_lineage.config import PowerBIConfig, StitchConfigError, load_config
from stitch_lineage.graph.dead import feeds_a_consumer
from stitch_lineage.graph.impact import (
    ColumnDiff,
    column_blast_radius,
    downstream,
    format_blast_radius,
    format_github_comment,
    impact_json,
)
from stitch_lineage.graph.schema import Confidence, EdgeType, Graph, Node, NodeType
from stitch_lineage.graph.search import search
from stitch_lineage.io.graph_store import read_graph
from stitch_lineage.io.powerbi_client import PowerBIAPIError, PowerBIClient
from stitch_lineage.payloads import PowerBIDatabaseMapping, PowerBITableMapping
from stitch_lineage.resolve.powerbi import bind_powerbi, resolve_powerbi

WORKSPACE = "11111111-1111-1111-1111-111111111111"
DATASET = "22222222-2222-2222-2222-222222222222"
REPORT = "33333333-3333-3333-3333-333333333333"
DASHBOARD = "44444444-4444-4444-4444-444444444444"
SCAN = "55555555-5555-5555-5555-555555555555"
TENANT = "66666666-6666-6666-6666-666666666666"
MODEL = "model.demo.fct_orders"
COLUMN = MODEL + "::order_total"
NAVIGATION = (
    'let Source = Sql.Database("server.example", "analytics"), '
    'dbo_orders = Source{[Schema="marts",Item="fct_orders"]}[Data] in dbo_orders'
)
DB = PowerBIDatabaseMapping(
    server="server.example",
    database="analytics",
    dbt_database="analytics",
    assume_name_preserving_columns=True,
)


def scan(expression=NAVIGATION):
    return {
        "workspaces": [
            {
                "id": WORKSPACE,
                "name": "Synthetic workspace",
                "datasets": [
                    {
                        "id": DATASET,
                        "name": "Orders semantic model",
                        "tables": [
                            {
                                "name": "Orders",
                                "columns": [
                                    {"name": "order_total", "dataType": "Decimal"},
                                    {"name": "Unknown", "dataType": "String"},
                                ],
                                "source": [{"expression": expression}],
                            }
                        ],
                    }
                ],
                "reports": [{"id": REPORT, "name": "Orders report", "datasetId": DATASET}],
                "dashboards": [
                    {
                        "id": DASHBOARD,
                        "displayName": "Orders dashboard",
                        "tiles": [{"reportId": REPORT, "datasetId": DATASET}],
                    }
                ],
            }
        ]
    }


def dbt_nodes():
    return [
        Node(
            node_id=MODEL,
            node_type=NodeType.MODEL,
            name="fct_orders",
            database="analytics",
            schema="marts",
            table="fct_orders",
        ),
        Node(node_id=COLUMN, node_type=NodeType.COLUMN, name="order_total", column="order_total"),
    ]


def test_resolution_and_impact():
    nodes, edges = resolve_powerbi(scan()["workspaces"])
    result = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    graph = Graph(nodes=[*dbt_nodes(), *nodes], edges=result.edges)
    assert result.coverage["powerbi_fields_bound"] == 1
    inferred_binding = next(e for e in result.edges if e.edge_type is EdgeType.BINDS_TO)
    assert inferred_binding.confidence is Confidence.INFERRED
    assert "explicitly assumed" in inferred_binding.evidence["powerbi"]
    assert len(result.coverage["powerbi_unresolved"]) == 1
    assert {x.node_type for x in downstream(graph, [COLUMN]).impacted[COLUMN]} == {
        NodeType.PBI_FIELD,
        NodeType.PBI_DATASET,
        NodeType.PBI_REPORT,
        NodeType.PBI_DASHBOARD,
    }
    assert all(
        e.confidence is Confidence.INFERRED for e in edges if e.to == f"pbi_report::{REPORT}"
    )
    radius = column_blast_radius(graph, COLUMN)
    assert "Orders report" in format_blast_radius(radius)
    assert "potential" in format_blast_radius(radius)
    report = downstream(graph, [COLUMN])
    diff = ColumnDiff(removed=[COLUMN])
    assert "Orders report" in format_github_comment(diff, report, graph)
    assert impact_json(diff, report, graph).powerbi_report_count == 1
    assert COLUMN in feeds_a_consumer(graph)
    assert any(r.node_type == NodeType.PBI_REPORT for r in search(graph, "Orders report"))
    assert NAVIGATION not in graph.model_dump_json()


def test_complex_queries_and_ambiguous_relations_are_not_guessed():
    nodes, edges = resolve_powerbi(
        scan(NAVIGATION.replace("in dbo_orders", "in Table.FirstN(dbo_orders, 1)"))["workspaces"]
    )
    assert bind_powerbi(dbt_nodes(), nodes, edges, [DB], []).coverage["powerbi_fields_bound"] == 0
    mapping = PowerBITableMapping(
        dataset_id=DATASET, table="Orders", dbt_model=MODEL, columns={"Unknown": "order_total"}
    )
    result = bind_powerbi(dbt_nodes(), nodes, edges, [], [mapping])
    assert result.coverage["powerbi_fields_bound"] == 1
    binding = next(e for e in result.edges if e.from_ == COLUMN)
    assert binding.confidence is Confidence.DECLARED
    assert next(n for n in nodes if n.node_id == binding.to).name == "Unknown"
    nodes, edges = resolve_powerbi(scan()["workspaces"])
    ambiguous = [*dbt_nodes(), dbt_nodes()[0].model_copy(update={"node_id": "model.other.orders"})]
    assert bind_powerbi(ambiguous, nodes, edges, [DB], []).coverage["powerbi_fields_bound"] == 0


def test_direct_navigation_does_not_establish_semantic_column_identity():
    # Scanner column metadata is indistinguishable from what we'd see after a
    # semantic-model rename or calculated column. A table match is not a column match.
    nodes, edges = resolve_powerbi(scan()["workspaces"])
    db = PowerBIDatabaseMapping(
        server="server.example", database="analytics", dbt_database="analytics"
    )
    result = bind_powerbi(dbt_nodes(), nodes, edges, [db], [])
    assert result.coverage["powerbi_fields_bound"] == 0
    assert not any(e.edge_type is EdgeType.BINDS_TO for e in result.edges)
    assert any(
        "physical column identity unverified" in gap
        for gap in result.coverage["powerbi_unresolved"]
    )
    mapping = PowerBITableMapping(
        dataset_id=DATASET, table="Orders", dbt_model=MODEL, columns={"Unknown": "order_total"}
    )
    reviewed = bind_powerbi(dbt_nodes(), nodes, edges, [db], [mapping])
    assert reviewed.coverage["powerbi_fields_bound"] == 1
    binding = next(e for e in reviewed.edges if e.edge_type is EdgeType.BINDS_TO)
    assert binding.confidence is Confidence.DECLARED
    assert next(n for n in nodes if n.node_id == binding.to).name == "Unknown"


@pytest.mark.parametrize(
    "expression",
    [NAVIGATION.replace('"marts"', '"Marts"'), NAVIGATION.replace('"fct_orders"', '"FCT_ORDERS"')],
)
def test_opt_in_fabric_does_not_match_wrong_case_relation(expression):
    dbt = dbt_nodes()
    for node in dbt:
        node.properties["warehouse"] = "fabric"
    nodes, edges = resolve_powerbi(scan(expression)["workspaces"])
    assert bind_powerbi(dbt, nodes, edges, [DB], []).coverage["powerbi_fields_bound"] == 0


def test_opt_in_fabric_does_not_match_wrong_case_column():
    dbt = dbt_nodes()
    for node in dbt:
        node.properties["warehouse"] = "fabric"
    dbt[1].column = dbt[1].name = "Order_Total"
    nodes, edges = resolve_powerbi(scan()["workspaces"])
    assert bind_powerbi(dbt, nodes, edges, [DB], []).coverage["powerbi_fields_bound"] == 0


def test_stale_schema_cannot_establish_inferred_bindings():
    payload = scan()
    payload["workspaces"][0]["datasets"][0]["schemaMayNotBeUpToDate"] = True
    nodes, edges = resolve_powerbi(payload["workspaces"])
    result = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    assert result.coverage["powerbi_fields_bound"] == 0
    assert any(
        "stale semantic model schema" in gap for gap in result.coverage["powerbi_unresolved"]
    )


def test_composite_model_reaches_downstream_reports_across_workspaces():
    payload = scan()
    child_id = "child-dataset"
    workspace = payload["workspaces"][0]
    payload["workspaces"].append(
        {
            "id": "other-workspace",
            "datasets": [
                {
                    "id": child_id,
                    "name": "Composite model",
                    "tables": [{"name": "Measures", "columns": []}],
                    "upstreamDatasets": [
                        {"targetDatasetId": DATASET, "groupId": WORKSPACE},
                        {"targetDatasetId": DATASET.upper(), "groupId": WORKSPACE},
                    ],
                }
            ],
            "reports": [{"id": "child-report", "name": "Composite report", "datasetId": child_id}],
        }
    )
    # Only the downstream composite model has a report; this cannot pass simply
    # because the original dataset's report was also reachable.
    workspace["reports"] = []
    workspace["dashboards"] = []
    nodes, edges = resolve_powerbi(payload["workspaces"])
    result = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    dependency = [
        e
        for e in edges
        if e.from_ == f"pbi_dataset::{DATASET}" and e.to == f"pbi_dataset::{child_id}"
    ]
    assert len(dependency) == 1
    assert dependency[0].confidence is Confidence.INFERRED
    graph = Graph(nodes=[*dbt_nodes(), *nodes], edges=result.edges)
    assert "Composite report" in format_blast_radius(column_blast_radius(graph, COLUMN))
    assert not any(
        "upstream semantic model" in gap for gap in result.coverage["powerbi_unresolved"]
    )


def test_missing_upstream_and_incomplete_schema_survive_offline_rebind():
    payload = scan()
    dataset = payload["workspaces"][0]["datasets"][0]
    dataset["upstreamDatasets"] = [
        {"targetDatasetId": "missing-model"},
        {"targetDatasetId": "MISSING-MODEL"},
    ]
    dataset["tables"].append({"name": "Incomplete table"})
    dataset["schemaRetrievalError"] = "raw error not stored"
    nodes, edges = resolve_powerbi(payload["workspaces"])
    result = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    gaps = result.coverage["powerbi_unresolved"]
    assert sum("upstream semantic model missing-model not in scan" in gap for gap in gaps) == 1
    assert any("Incomplete table: column schema missing" in gap for gap in gaps)
    assert any("schema missing or stale" in gap for gap in gaps)
    assert all("missing-model" not in (e.from_, e.to) for e in edges)
    graph = Graph(nodes=nodes, edges=edges)
    restored = Graph.model_validate_json(graph.model_dump_json())
    assert "raw error not stored" not in restored.model_dump_json()
    assert (
        bind_powerbi(dbt_nodes(), restored.nodes, restored.edges, [DB], []).coverage
        == result.coverage
    )


def test_malformed_dependency_metadata_is_a_gap_not_a_crash():
    payload = scan()
    workspace = payload["workspaces"][0]
    workspace["datasets"][0]["upstreamDatasets"] = [{"targetDatasetId": 123}]
    workspace["reports"][0]["datasetId"] = 456
    workspace["dashboards"][0]["tiles"] = [{"reportId": 789}, {"datasetId": DATASET}]
    nodes, edges = resolve_powerbi(payload["workspaces"])
    result = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    gaps = result.coverage["powerbi_unresolved"]
    assert any("upstream semantic model reference incomplete" in gap for gap in gaps)
    assert any("Orders report: semantic model not in scan" in gap for gap in gaps)
    assert any("dashboard tile metadata unavailable" in gap for gap in gaps)
    assert any(
        e.from_ == f"pbi_dataset::{DATASET}" and e.to == f"pbi_dashboard::{DASHBOARD}"
        for e in edges
    )


def test_cross_workspace_and_missing_schema():
    payload = scan()
    workspace = payload["workspaces"][0]
    reports = workspace.pop("reports")
    payload["workspaces"].append({"id": "other", "name": "Other workspace", "reports": reports})
    workspace["datasets"][0].pop("tables")
    nodes, edges = resolve_powerbi(payload["workspaces"])
    res = bind_powerbi(dbt_nodes(), nodes, edges, [DB], [])
    assert any(
        e.from_ == f"pbi_dataset::{DATASET}" and e.to == f"pbi_report::{REPORT}" for e in edges
    )
    assert "schema missing" in res.coverage["powerbi_unresolved"][0]


def test_live_scanner_auth_and_poll():
    cfg = PowerBIConfig(
        tenant_id=TENANT, client_id="client", client_secret="secret", workspace_ids=[WORKSPACE]
    )
    token = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    base = PowerBIClient.BASE
    with responses.RequestsMock() as mock:
        mock.post(token, json={"access_token": "token"})
        mock.post(f"{base}/getInfo", json={"id": SCAN})
        mock.get(f"{base}/scanStatus/{SCAN}", json={"status": "Running"})
        mock.get(f"{base}/scanStatus/{SCAN}", json={"status": "Succeeded"})
        mock.get(f"{base}/scanResult/{SCAN}", json=scan())
        assert PowerBIClient(cfg, poll_interval=0).fetch_all() == scan()["workspaces"]
        assert mock.calls[0].request.headers.get("Authorization") is None
        request = mock.calls[1].request
        assert request.headers["Authorization"] == "Bearer token"
        assert "datasetSchema=true" in request.url
        assert json.loads(request.body) == {"workspaces": [WORKSPACE]}


def test_scan_failure_is_reported():
    cfg = PowerBIConfig(
        tenant_id=TENANT, client_id="client", client_secret="secret", workspace_ids=[WORKSPACE]
    )
    with responses.RequestsMock() as mock:
        mock.post(
            f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token",
            json={"access_token": "token"},
        )
        mock.post(f"{PowerBIClient.BASE}/getInfo", json={"id": SCAN})
        mock.get(f"{PowerBIClient.BASE}/scanStatus/{SCAN}", json={"status": "Failed"})
        with pytest.raises(PowerBIAPIError, match="scan failed"):
            PowerBIClient(cfg, poll_interval=0).fetch_all()


def test_config_secret_and_lazy_env(tmp_path):
    config = tmp_path / "stitch.yml"
    config.write_text(f"""
powerbi:
  tenant_id: {TENANT}
  client_id: client
  client_secret: ${{PBI_SECRET}}
  workspace_ids: [{WORKSPACE}]
""")
    cfg = load_config(config, env={})
    assert cfg.metabase is None
    with pytest.raises(StitchConfigError, match="PBI_SECRET"):
        cfg.powerbi.require_env()
    config.write_text(config.read_text().replace("${PBI_SECRET}", "literal-secret"))
    with pytest.raises(StitchConfigError, match="environment variable reference"):
        load_config(config)


def test_powerbi_only_build_search_impact_and_offline_reuse(tmp_path):
    fixtures = Path(__file__).parent / "fixtures" / "dbt"
    target = tmp_path / "target"
    target.mkdir()
    for f in ("manifest.json", "catalog.json"):
        shutil.copy(fixtures / f, target / f)
    config = tmp_path / "stitch.yml"
    config.write_text(f"""
powerbi:
  scan_file: scan.json
  tables:
    - dataset_id: {DATASET}
      table: Orders
      dbt_model: {MODEL}
      columns:
        order_total: order_total
""")
    (tmp_path / "scan.json").write_text(json.dumps(scan()))
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, [*args, "--config", str(config)])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    assert "Power BI fields" in invoke("build")
    graph_path = tmp_path / ".stitch" / "graph.json"
    graph = read_graph(graph_path)
    assert graph.coverage.powerbi_fields_bound == 1
    assert graph.metabase_version is None
    assert "Orders report" in invoke("search", "Orders report")
    assert "Orders report" in invoke("impact", "--column", "fct_orders.order_total")
    assert "Unknown" in invoke("doctor", "--powerbi")
    (tmp_path / "scan.json").unlink()
    assert "up to date" in invoke("build", "--no-powerbi", "--check")
    assert "up to date" in invoke("build", "--no-metabase", "--check")
