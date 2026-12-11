"""Coverage for Power BI dashboards and their scanned tile dependencies."""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from stitch_lineage.cli import app
from stitch_lineage.graph.schema import Confidence, EdgeType, Graph, NodeType
from stitch_lineage.io.graph_store import read_graph
from stitch_lineage.resolve.powerbi import bind_powerbi, resolve_powerbi

DASHBOARD_WORKSPACE = "11111111-1111-1111-1111-111111111111"
REPORT_WORKSPACE = "22222222-2222-2222-2222-222222222222"
MODEL_WORKSPACE = "33333333-3333-3333-3333-333333333333"
DASHBOARD_ID = "aaaaaaa1-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
REPORT_ID = "bbbbbbb2-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
DATASET_ID = "ccccccc3-cccc-cccc-cccc-cccccccccccc"
MISSING_REPORT = "ddddddd4-dddd-dddd-dddd-dddddddddddd"
MISSING_DATASET = "eeeeeee5-eeee-eeee-eeee-eeeeeeeeeeee"


def _dashboard_workspace(tiles):
    return {
        "id": DASHBOARD_WORKSPACE,
        "name": "Dashboard workspace",
        "dashboards": [{"id": DASHBOARD_ID, "displayName": "Sales overview", "tiles": tiles}],
    }


def _report_workspace():
    return {
        "id": REPORT_WORKSPACE,
        "reports": [{"id": REPORT_ID, "name": "Sales report", "datasetId": DATASET_ID}],
    }


def _model_workspace():
    return {
        "id": MODEL_WORKSPACE,
        "datasets": [
            {"id": DATASET_ID, "name": "Sales model", "tables": [{"name": "Sales", "columns": []}]}
        ],
    }


def _bind(workspaces):
    nodes, edges = resolve_powerbi(workspaces)
    return bind_powerbi([], nodes, edges, [], [])


def test_dashboard_resolves_cross_workspace_report_and_dataset_once():
    tile = {"reportId": REPORT_ID, "datasetId": DATASET_ID, "datasetWorkspaceId": MODEL_WORKSPACE}
    repeated = {"reportId": REPORT_ID.upper(), "datasetId": DATASET_ID.upper()}
    result = _bind(
        [_dashboard_workspace([tile, repeated]), _report_workspace(), _model_workspace()]
    )
    dashboard = next(n for n in result.nodes if n.node_type is NodeType.PBI_DASHBOARD)
    assert dashboard.properties["tile_report_ids"] == [REPORT_ID]
    assert dashboard.properties["tile_dataset_ids"] == [DATASET_ID]
    assert result.coverage["powerbi_unresolved"] == []
    assert {
        (e.from_, e.edge_type, e.confidence) for e in result.edges if e.to == dashboard.node_id
    } == {
        (f"pbi_report::{REPORT_ID}", EdgeType.APPEARS_ON, Confidence.EXACT),
        (f"pbi_dataset::{DATASET_ID}", EdgeType.CONSUMED_BY, Confidence.INFERRED),
    }
    assert len(result.edges) == 3  # including the model-to-report edge


def test_missing_dashboard_references_are_reported_without_dangling_edges():
    tiles = [
        {"reportId": MISSING_REPORT, "datasetId": DATASET_ID},
        {"reportId": REPORT_ID, "datasetId": MISSING_DATASET},
        {"reportId": MISSING_REPORT.upper(), "datasetId": MISSING_DATASET.upper()},
    ]
    result = _bind([_dashboard_workspace(tiles), _report_workspace(), _model_workspace()])
    dashboard = next(n for n in result.nodes if n.node_type is NodeType.PBI_DASHBOARD)
    assert dashboard.properties["tile_report_ids"] == sorted([REPORT_ID, MISSING_REPORT])
    assert dashboard.properties["tile_dataset_ids"] == sorted([DATASET_ID, MISSING_DATASET])
    assert result.coverage["powerbi_unresolved"] == [
        f"Dashboard workspace / Sales overview ({DASHBOARD_ID}): dashboard tile report "
        f"{MISSING_REPORT} not in scan",
        f"Dashboard workspace / Sales overview ({DASHBOARD_ID}): dashboard tile semantic model "
        f"{MISSING_DATASET} not in scan",
    ]
    node_ids = {n.node_id for n in result.nodes}
    assert all(e.from_ in node_ids and e.to in node_ids for e in result.edges)
    assert len(result.edges) == 3  # both valid dashboard links survive


@pytest.mark.parametrize("tiles", [[], [{"id": "text-tile", "title": "Welcome"}]])
def test_empty_dashboard_and_non_data_tiles_are_not_coverage_gaps(tiles):
    result = _bind([_dashboard_workspace(tiles)])
    assert result.coverage["powerbi_unresolved"] == []
    assert result.edges == []


@pytest.mark.parametrize("omit_tiles", [True, False])
def test_unavailable_tile_metadata_is_a_coverage_gap(omit_tiles):
    workspace = _dashboard_workspace(None)
    if omit_tiles:
        del workspace["dashboards"][0]["tiles"]
    result = _bind([workspace])
    assert result.coverage["powerbi_unresolved"] == [
        f"Dashboard workspace / Sales overview ({DASHBOARD_ID}): "
        "dashboard tile metadata unavailable; rescan workspace"
    ]


def test_graph_serialization_preserves_dashboard_coverage_for_rebind():
    result = _bind([_dashboard_workspace([{"reportId": MISSING_REPORT}])])
    graph = Graph(nodes=result.nodes, edges=result.edges)
    restored = Graph.model_validate_json(graph.model_dump_json())
    offline = bind_powerbi([], restored.nodes, restored.edges, [], [])
    assert offline.coverage == result.coverage


def test_legacy_dashboard_graph_without_tile_metadata_requests_rescan():
    result = _bind([_dashboard_workspace([])])
    dashboard = result.nodes[0]
    dashboard.properties = {
        k: v for k, v in dashboard.properties.items() if not k.startswith("tile_")
    }
    rebound = bind_powerbi([], result.nodes, result.edges, [], [])
    assert "rescan workspace" in rebound.coverage["powerbi_unresolved"][0]


def test_doctor_reports_missing_dashboard_refs_after_offline_build(tmp_path):
    fixtures = Path(__file__).parent / "fixtures" / "dbt"
    target = tmp_path / "target"
    target.mkdir()
    for filename in ("manifest.json", "catalog.json"):
        shutil.copy(fixtures / filename, target / filename)
    config = tmp_path / "stitch.yml"
    config.write_text("powerbi:\n  scan_file: scan.json\n")
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(
        json.dumps({"workspaces": [_dashboard_workspace([{"reportId": MISSING_REPORT}])]})
    )
    runner = CliRunner()

    def run(*args):
        result = runner.invoke(app, [*args, "--config", str(config)])
        assert result.exit_code == 0, result.output
        return result.output

    run("build")
    graph_path = tmp_path / ".stitch" / "graph.json"
    before = read_graph(graph_path).coverage.powerbi_unresolved
    assert len(before) == 1
    assert MISSING_REPORT in run("doctor", "--powerbi")
    scan_file.unlink()
    assert "up to date" in run("build", "--no-powerbi", "--check")
    run("build", "--no-powerbi")
    assert read_graph(graph_path).coverage.powerbi_unresolved == before
    assert MISSING_REPORT in run("doctor", "--powerbi")
