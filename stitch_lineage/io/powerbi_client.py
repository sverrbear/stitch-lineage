"""Read-only Power BI workspace scanner (Microsoft Fabric admin REST API)."""

import json
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import requests

from stitch_lineage.config import PowerBIConfig

_RETRY_ATTEMPTS = 4
_MAX_RETRY_DELAY = 120
_REQUEST_TIMEOUT = 30
_TRANSIENT_STATUS = {408, 500, 502, 503, 504}


class PowerBIAPIError(Exception):
    """A scan could not be retrieved; no partial graph should be written."""


def load_scan(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PowerBIAPIError(f"could not read Power BI scan: {path}") from exc
    return _workspaces(payload)


def _invalid(path: str, expected: str) -> PowerBIAPIError:
    # Use the field path, not a raw API value (which may contain private metadata).
    return PowerBIAPIError(f"invalid Power BI scan metadata at {path}: expected {expected}")


def _objects(obj: dict, key: str, path: str) -> list[dict[str, Any]]:
    """An optional array can be missing or null, but must not silently lose malformed items."""
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise _invalid(f"{path}.{key}", "an array")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise _invalid(f"{path}.{key}[{index}]", "an object")
    return value


def _strings(
    obj: dict, path: str, *, required: tuple[str, ...] = (), optional: tuple[str, ...] = ()
) -> None:
    for key in required:
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            raise _invalid(f"{path}.{key}", "a nonempty string")
    for key in optional:
        if obj.get(key) is not None and not isinstance(obj[key], str):
            raise _invalid(f"{path}.{key}", "a string")


def _boolean(obj: dict, key: str, path: str) -> None:
    if obj.get(key) is not None and not isinstance(obj[key], bool):
        raise _invalid(f"{path}.{key}", "a boolean")


def _validate_workspace(workspace: dict, path: str) -> None:
    _strings(workspace, path, required=("id",), optional=("name", "dataRetrievalState"))
    state = workspace.get("dataRetrievalState")
    # GetScanResult can include retrieval errors/disabled metadata flags for an individual
    # workspace even when the scan job succeeded. The field is optional and Microsoft
    # documents it as an open string, so fail closed for any non-success flag.
    if state is not None and state.strip().casefold() not in {
        "",
        "none",
        "success",
        "succeeded",
        "complete",
        "completed",
    }:
        raise PowerBIAPIError(
            f"Power BI workspace retrieval incomplete at {path}.dataRetrievalState; "
            "check metadata scanning permissions and retry"
        )

    for i, dataset in enumerate(_objects(workspace, "datasets", path)):
        ds_path = f"{path}.datasets[{i}]"
        _strings(dataset, ds_path, required=("id",), optional=("name", "description"))
        _boolean(dataset, "schemaMayNotBeUpToDate", ds_path)
        for j, table in enumerate(_objects(dataset, "tables", ds_path)):
            table_path = f"{ds_path}.tables[{j}]"
            _strings(table, table_path, required=("name",))
            for k, column in enumerate(_objects(table, "columns", table_path)):
                column_path = f"{table_path}.columns[{k}]"
                _strings(column, column_path, required=("name",), optional=("dataType",))
                _boolean(column, "isHidden", column_path)
            for k, source in enumerate(_objects(table, "source", table_path)):
                _strings(source, f"{table_path}.source[{k}]", optional=("expression",))
    for i, report in enumerate(_objects(workspace, "reports", path)):
        _strings(report, f"{path}.reports[{i}]", required=("id",), optional=("name", "datasetId"))
    for i, dashboard in enumerate(_objects(workspace, "dashboards", path)):
        dash_path = f"{path}.dashboards[{i}]"
        _strings(dashboard, dash_path, required=("id",), optional=("displayName",))
        for j, tile in enumerate(_objects(dashboard, "tiles", dash_path)):
            _strings(tile, f"{dash_path}.tiles[{j}]", optional=("reportId", "datasetId"))


def _workspaces(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("workspaces"), list):
        raise PowerBIAPIError("Power BI scan is missing its workspaces array")
    workspaces = _objects(payload, "workspaces", "scan")
    seen = set()
    for i, workspace in enumerate(workspaces):
        path = f"scan.workspaces[{i}]"
        _validate_workspace(workspace, path)
        identity = workspace["id"].casefold()
        if identity in seen:
            raise _invalid(f"{path}.id", "a unique workspace ID")
        seen.add(identity)
    return workspaces


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    """Honor Retry-After (seconds or an HTTP date), otherwise use exponential backoff."""
    header = response.headers.get("Retry-After") if response is not None else None
    if header:
        try:
            delay = int(header)
            if delay >= 0:
                return delay
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(header).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    return 2**attempt


class PowerBIClient:
    BASE = "https://api.powerbi.com/v1.0/myorg/admin/workspaces"

    def __init__(self, config: PowerBIConfig, *, poll_interval: float = 5, timeout: int = 600):
        self.config = config
        self.poll_interval = poll_interval
        self.timeout = timeout

    def _request(
        self,
        session: requests.Session,
        method: str,
        url: str,
        *,
        retry_safe: bool = False,
        deadline: float | None = None,
        **kwargs: Any,
    ) -> dict:
        # GETs and token requests can be retried. A scan-start POST, however, may
        # have created a scan despite a network error or 5xx response. Retry it
        # only on explicit throttling (429), which means the request was rejected.
        retry_safe = retry_safe or method == "GET"
        for attempt in range(_RETRY_ATTEMPTS):
            remaining = deadline - time.monotonic() if deadline is not None else _REQUEST_TIMEOUT
            if remaining <= 0:
                raise PowerBIAPIError("Power BI workspace scan timed out")
            response = None
            try:
                response = session.request(
                    method, url, timeout=min(_REQUEST_TIMEOUT, remaining), **kwargs
                )
            except (requests.ConnectionError, requests.Timeout):
                error = PowerBIAPIError(f"Power BI request failed ({method})")
                retry = retry_safe
            except requests.RequestException:
                raise PowerBIAPIError(f"Power BI request failed ({method})") from None
            else:
                if response.ok:
                    try:
                        result = response.json()
                    except ValueError:
                        raise PowerBIAPIError("Power BI returned invalid JSON") from None
                    if not isinstance(result, dict):
                        raise PowerBIAPIError("unexpected Power BI response")
                    return result
                status = response.status_code
                error = PowerBIAPIError(f"Power BI HTTP {status} ({method})")
                retry = status == 429 or (retry_safe and status in _TRANSIENT_STATUS)
            if not retry or attempt == _RETRY_ATTEMPTS - 1:
                raise error from None
            delay = _retry_delay(response, attempt)
            # Never shorten a server's Retry-After. If it exceeds the retry
            # budget, abort and let the caller retry the complete build later.
            if delay > _MAX_RETRY_DELAY:
                raise PowerBIAPIError(f"{error}; retry delay exceeds limit, try again later")
            if deadline is not None and delay >= deadline - time.monotonic():
                raise PowerBIAPIError("Power BI workspace scan timed out")
            time.sleep(delay)
        raise AssertionError("unreachable")

    def _token(self, session: requests.Session) -> str:
        cfg = self.config
        try:
            tenant = str(UUID(cfg.tenant_id or ""))
        except ValueError as exc:
            raise PowerBIAPIError("powerbi.tenant_id must be an Entra tenant UUID") from exc
        result = self._request(
            session,
            "POST",
            f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            retry_safe=True,
            data={
                "client_id": cfg.client_id,
                "client_secret": cfg.client_secret,
                "grant_type": "client_credentials",
                "scope": "https://analysis.windows.net/powerbi/api/.default",
            },
        )
        token = result.get("access_token")
        if not isinstance(token, str) or not token:
            raise PowerBIAPIError("Entra did not return an access token")
        return token

    def fetch_all(self) -> list[dict[str, Any]]:
        try:
            ids = list(dict.fromkeys(str(UUID(i)) for i in self.config.workspace_ids))
        except ValueError as exc:
            raise PowerBIAPIError("powerbi.workspace_ids must contain workspace UUIDs") from exc
        result = []
        with requests.Session() as session:
            session.headers["Authorization"] = f"Bearer {self._token(session)}"
            for start in range(0, len(ids), 100):
                batch = ids[start : start + 100]
                scan = self._request(
                    session,
                    "POST",
                    f"{self.BASE}/getInfo",
                    params={
                        "lineage": "true",
                        "datasetSchema": "true",
                        "datasetExpressions": "true",
                    },
                    json={"workspaces": batch},
                )
                try:
                    scan_id = str(UUID(scan["id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    raise PowerBIAPIError("Power BI did not return a scan ID") from exc
                deadline = time.monotonic() + self.timeout
                while time.monotonic() < deadline:
                    status = self._request(
                        session, "GET", f"{self.BASE}/scanStatus/{scan_id}", deadline=deadline
                    )
                    if status.get("status") == "Succeeded":
                        break
                    if status.get("status") not in ("NotStarted", "Running"):
                        raise PowerBIAPIError("Power BI workspace scan failed")
                    time.sleep(min(self.poll_interval, max(0, deadline - time.monotonic())))
                else:
                    raise PowerBIAPIError("Power BI workspace scan timed out")
                workspaces = _workspaces(
                    self._request(session, "GET", f"{self.BASE}/scanResult/{scan_id}")
                )
                if set(batch) != {str(w["id"]).lower() for w in workspaces}:
                    raise PowerBIAPIError("Power BI scan did not return all requested workspaces")
                result.extend(workspaces)
        return result
