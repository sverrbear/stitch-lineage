"""Guard against incomplete scans and unsafe retry behaviour."""

import json
from email.utils import formatdate

import pytest
import requests
import responses

from stitch_lineage.config import PowerBIConfig
from stitch_lineage.io.powerbi_client import PowerBIAPIError, PowerBIClient, load_scan

WORKSPACE = "11111111-1111-1111-1111-111111111111"
TENANT = "22222222-2222-2222-2222-222222222222"
SCAN = "33333333-3333-3333-3333-333333333333"
TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
START_URL = f"{PowerBIClient.BASE}/getInfo"
STATUS_URL = f"{PowerBIClient.BASE}/scanStatus/{SCAN}"
RESULT_URL = f"{PowerBIClient.BASE}/scanResult/{SCAN}"


def client(*, timeout=600):
    return PowerBIClient(
        PowerBIConfig(
            tenant_id=TENANT,
            client_id="example",
            client_secret="never-print-this",
            workspace_ids=[WORKSPACE],
        ),
        poll_interval=0,
        timeout=timeout,
    )


@pytest.mark.parametrize(
    "state",
    [
        "Failed",
        "Partial",
        "DatasetSchemaDisabledByAdmin; DatasetExpressionsDisabledByAdmin",
        "UpstreamLineageErrors",
        "Success; Partial",
    ],
)
def test_incomplete_workspace_rejected_online_and_offline(tmp_path, state):
    payload = {"workspaces": [{"id": WORKSPACE, "dataRetrievalState": state}]}
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(json.dumps(payload))
    with pytest.raises(PowerBIAPIError, match="workspace retrieval incomplete"):
        load_scan(scan_file)

    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, json={"id": SCAN})
        mock.get(STATUS_URL, json={"status": "Succeeded"})
        mock.get(RESULT_URL, json=payload)
        with pytest.raises(PowerBIAPIError, match="workspace retrieval incomplete"):
            client().fetch_all()


@pytest.mark.parametrize(
    ("workspace", "field"),
    [
        ({"datasets": {}}, "datasets"),
        ({"datasets": [None]}, r"datasets\[0\]"),
        ({"datasets": [{}]}, r"datasets\[0\].id"),
        ({"datasets": [{"id": "ds", "tables": "not an array"}]}, "tables"),
        ({"datasets": [{"id": "ds", "tables": [{}]}]}, r"tables\[0\].name"),
        (
            {"datasets": [{"id": "ds", "tables": [{"name": "t", "columns": [False]}]}]},
            r"columns\[0\]",
        ),
        (
            {"datasets": [{"id": "ds", "tables": [{"name": "t", "columns": [{}]}]}]},
            r"columns\[0\].name",
        ),
        (
            {"datasets": [{"id": "ds", "tables": [{"name": "t", "source": [False]}]}]},
            r"source\[0\]",
        ),
        (
            {"datasets": [{"id": "ds", "tables": [{"name": "t", "source": [{"expression": 1}]}]}]},
            "expression",
        ),
        ({"reports": [{"id": "r", "datasetId": 2}]}, "datasetId"),
        ({"dashboards": [{"id": "d", "tiles": [{}, "bad"]}]}, r"tiles\[1\]"),
        ({"dashboards": [{"id": "d", "tiles": [{"reportId": {}}]}]}, "reportId"),
    ],
)
def test_invalid_nested_metadata_rejected(tmp_path, workspace, field):
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(json.dumps({"workspaces": [{"id": WORKSPACE, **workspace}]}))
    with pytest.raises(PowerBIAPIError, match=field):
        load_scan(scan_file)


@pytest.mark.parametrize("state", [None, "", "None", "Success", "Succeeded"])
def test_optional_metadata_and_non_data_tiles_accepted(tmp_path, state):
    workspace = {
        "id": WORKSPACE,
        "dataRetrievalState": state,
        "datasets": [{"id": "ds"}, {"id": "ds2", "tables": None}],
        "dashboards": [
            {"id": "dash", "tiles": [{"id": "tile", "title": "Text tile"}]},
            {"id": "dash2", "tiles": None},
            {"id": "dash3"},
        ],
        "reports": [{"id": "report"}],
    }
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(json.dumps({"workspaces": [workspace]}))
    assert load_scan(scan_file) == [workspace]


def test_duplicate_workspace_rejected(tmp_path):
    scan_file = tmp_path / "scan.json"
    scan_file.write_text(json.dumps({"workspaces": [{"id": WORKSPACE}, {"id": WORKSPACE}]}))
    with pytest.raises(PowerBIAPIError, match="unique workspace ID"):
        load_scan(scan_file)


def test_safe_retries_honor_retry_after_and_exponential_backoff(monkeypatch):
    delays = []
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, status=503)
        mock.post(TOKEN_URL, json={"access_token": "token"})
        # Explicit 429 rejection is safe to retry for the scan-start POST.
        mock.post(START_URL, status=429, headers={"Retry-After": "3"})
        mock.post(START_URL, json={"id": SCAN})
        # Polling retries connection errors and server errors with backoff.
        mock.get(STATUS_URL, body=requests.Timeout("transient"))
        mock.get(STATUS_URL, status=502)
        mock.get(STATUS_URL, json={"status": "Succeeded"})
        mock.get(RESULT_URL, status=503, headers={"Retry-After": "4"})
        mock.get(RESULT_URL, json={"workspaces": [{"id": WORKSPACE}]})
        assert client().fetch_all() == [{"id": WORKSPACE}]
    assert delays == [1, 3, 1, 2, 4]


def test_retry_after_http_date(monkeypatch):
    delays = []
    now = 1_700_000_000
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.time", lambda: now)
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, json={"id": SCAN})
        mock.get(STATUS_URL, json={"status": "Succeeded"})
        mock.get(RESULT_URL, status=429, headers={"Retry-After": formatdate(now + 12, usegmt=True)})
        mock.get(RESULT_URL, json={"workspaces": [{"id": WORKSPACE}]})
        assert client().fetch_all() == [{"id": WORKSPACE}]
    assert delays == [12]


@pytest.mark.parametrize("status", [400, 401, 403, 500, 502, 503, 504])
def test_scan_start_not_retried_for_uncertain_or_permanent_errors(monkeypatch, status):
    delays = []
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, status=status, json={"message": "never-print-this"})
        with pytest.raises(PowerBIAPIError, match=f"HTTP {status}") as error:
            client().fetch_all()
        assert len(mock.calls) == 2
        assert "never-print-this" not in str(error.value)
    assert delays == []


def test_scan_start_timeout_not_retried_and_no_secret_logged(monkeypatch):
    delays = []
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, body=requests.Timeout("never-print-this"))
        with pytest.raises(PowerBIAPIError, match="request failed") as error:
            client().fetch_all()
        assert len(mock.calls) == 2
        assert "never-print-this" not in str(error.value)
        assert error.value.__suppress_context__
    assert delays == []


def test_retries_are_bounded(monkeypatch):
    delays = []
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, json={"id": SCAN})
        mock.get(STATUS_URL, status=503)
        with pytest.raises(PowerBIAPIError, match="HTTP 503"):
            client().fetch_all()
        assert len(mock.calls) == 6
    assert delays == [1, 2, 4]


@pytest.mark.parametrize(
    ("timeout", "retry_after", "message"),
    [(600, 121, "retry delay exceeds limit"), (1, 10, "scan timed out")],
)
def test_retry_after_never_shortened(monkeypatch, timeout, retry_after, message):
    delays = []
    monkeypatch.setattr("stitch_lineage.io.powerbi_client.time.sleep", delays.append)
    with responses.RequestsMock() as mock:
        mock.post(TOKEN_URL, json={"access_token": "token"})
        mock.post(START_URL, json={"id": SCAN})
        mock.get(STATUS_URL, status=429, headers={"Retry-After": str(retry_after)})
        with pytest.raises(PowerBIAPIError, match=message):
            client(timeout=timeout).fetch_all()
        assert len(mock.calls) == 3
    assert delays == []
