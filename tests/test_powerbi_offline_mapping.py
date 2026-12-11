"""Offline binding needs the mappings, not the scanner's connection settings."""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from stitch_lineage.cli import app
from stitch_lineage.config import StitchConfigError, load_config
from stitch_lineage.io.graph_store import read_graph
from stitch_lineage.io.powerbi_client import PowerBIClient

WORKSPACE = "11111111-1111-1111-1111-111111111111"
DATASET = "22222222-2222-2222-2222-222222222222"
REPORT = "33333333-3333-3333-3333-333333333333"
TENANT = "44444444-4444-4444-4444-444444444444"
CLIENT = "55555555-5555-5555-5555-555555555555"

LIVE_SOURCE = """\
  tenant_id: ${PBI_TEST_TENANT}
  client_id: ${PBI_TEST_CLIENT}
  client_secret: ${PBI_TEST_SECRET}
  workspace_ids: ["${PBI_TEST_WORKSPACE}"]
"""
FILE_SOURCE = """\
  scan_file: ${PBI_TEST_SCAN_FILE}
"""
DATABASE_MAPPING = """\
  databases:
    - server: server.example
      database: analytics
      dbt_database: ${PBI_TEST_DBT_DATABASE}
      assume_name_preserving_columns: true
"""
TABLE_MAPPING = """\
  tables:
    - dataset_id: ${PBI_TEST_DATASET}
      table: Orders
      dbt_model: model.demo.fct_orders
      columns:
        order_total: ${PBI_TEST_COLUMN}
"""
SCAN = {
    "workspaces": [
        {
            "id": WORKSPACE,
            "name": "Sales",
            "datasets": [
                {
                    "id": DATASET,
                    "name": "Orders",
                    "tables": [
                        {
                            "name": "Orders",
                            "columns": [{"name": "order_total", "dataType": "Decimal"}],
                            "source": [
                                {
                                    "expression": (
                                        'let Source = Sql.Database("server.example", "analytics"), '
                                        'Orders = Source{[Schema="marts",Item="fct_orders"]}[Data] '
                                        "in Orders"
                                    )
                                }
                            ],
                        }
                    ],
                }
            ],
            "reports": [{"id": REPORT, "name": "Sales report", "datasetId": DATASET}],
        }
    ]
}

SOURCE_VARS = {
    "PBI_TEST_TENANT": TENANT,
    "PBI_TEST_CLIENT": CLIENT,
    "PBI_TEST_SECRET": "test-secret",
    "PBI_TEST_WORKSPACE": WORKSPACE,
    "PBI_TEST_SCAN_FILE": "scan.json",
}


def _project(tmp_path, monkeypatch, source, mapping):
    fixtures = Path(__file__).parent / "fixtures" / "dbt"
    target = tmp_path / "target"
    target.mkdir()
    for name in ("manifest.json", "catalog.json"):
        shutil.copy(fixtures / name, target / name)
    config = tmp_path / "stitch.yml"
    config.write_text("powerbi:\n" + source + mapping)
    (tmp_path / "scan.json").write_text(json.dumps(SCAN))
    for name, value in SOURCE_VARS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PBI_TEST_DBT_DATABASE", "analytics")
    monkeypatch.setenv("PBI_TEST_DATASET", DATASET)
    monkeypatch.setenv("PBI_TEST_COLUMN", "order_total")
    monkeypatch.setattr(PowerBIClient, "fetch_all", lambda self: SCAN["workspaces"])

    result = CliRunner().invoke(app, ["build", "--config", str(config)])
    assert result.exit_code == 0, (result.output, result.exception)
    graph_path = tmp_path / ".stitch" / "graph.json"
    assert read_graph(graph_path).coverage.powerbi_fields_bound == 1
    return config, graph_path


@pytest.mark.parametrize("offline_flag", ["--no-powerbi", "--no-metabase"])
@pytest.mark.parametrize("source", [LIVE_SOURCE, FILE_SOURCE], ids=["live", "scan-file"])
def test_offline_build_without_scan_settings_preserves_bindings(
    tmp_path, monkeypatch, source, offline_flag
):
    config, graph_path = _project(tmp_path, monkeypatch, source, DATABASE_MAPPING)
    for name in SOURCE_VARS:
        monkeypatch.delenv(name)
    (tmp_path / "scan.json").unlink()

    def unexpected_fetch(self):
        pytest.fail("offline build should not call the Power BI API")

    monkeypatch.setattr(PowerBIClient, "fetch_all", unexpected_fetch)
    cfg = load_config(config)
    assert cfg.powerbi.missing_env
    assert cfg.powerbi.missing_mapping_env == []
    cfg.powerbi.require_mapping_env()
    result = CliRunner().invoke(app, ["build", offline_flag, "--check", "--config", str(config)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "up to date" in result.output
    assert read_graph(graph_path).coverage.powerbi_fields_bound == 1


@pytest.mark.parametrize("offline_flag", ["--no-powerbi", "--no-metabase"])
@pytest.mark.parametrize(
    ("mapping", "missing"),
    [
        (DATABASE_MAPPING, "PBI_TEST_DBT_DATABASE"),
        (TABLE_MAPPING, "PBI_TEST_DATASET"),
        (TABLE_MAPPING, "PBI_TEST_COLUMN"),
    ],
    ids=["database", "table", "column"],
)
def test_offline_build_with_unset_mapping_fails_before_work(
    tmp_path, monkeypatch, offline_flag, mapping, missing
):
    config, graph_path = _project(tmp_path, monkeypatch, LIVE_SOURCE, mapping)
    original = graph_path.read_bytes()
    for name in SOURCE_VARS:
        monkeypatch.delenv(name)
    monkeypatch.delenv(missing)

    cfg = load_config(config)
    assert cfg.powerbi.missing_mapping_env == [missing]
    with pytest.raises(StitchConfigError, match=missing):
        cfg.powerbi.require_mapping_env()

    def unexpected_docs(*args, **kwargs):
        pytest.fail("build should validate mapping variables before generating dbt docs")

    monkeypatch.setattr("stitch_lineage.cli.run_docs_generate", unexpected_docs)
    result = CliRunner().invoke(app, ["build", offline_flag, "--docs", "--config", str(config)])
    assert result.exit_code == 1, (result.output, result.exception)
    assert f"Power BI mapping environment variables not set: {missing}" in result.output
    assert graph_path.read_bytes() == original
    assert read_graph(graph_path).coverage.powerbi_fields_bound == 1
    # Graph-reading commands still work on laptops with missing binding settings.
    result = CliRunner().invoke(app, ["search", "Sales report", "--config", str(config)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Sales report" in result.output


def test_overlapping_source_and_mapping_environment_variable_is_required_for_binding(tmp_path):
    path = tmp_path / "stitch.yml"
    path.write_text(
        "powerbi:\n"
        + LIVE_SOURCE
        + DATABASE_MAPPING.replace("PBI_TEST_DBT_DATABASE", "PBI_TEST_TENANT")
    )
    cfg = load_config(path, env={})
    assert cfg.powerbi.missing_mapping_env == ["PBI_TEST_TENANT"]
    with pytest.raises(StitchConfigError, match="PBI_TEST_TENANT"):
        cfg.powerbi.require_mapping_env()
    with pytest.raises(StitchConfigError, match="PBI_TEST_SECRET"):
        cfg.powerbi.require_env()
