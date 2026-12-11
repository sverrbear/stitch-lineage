"""Select supported SQL parsers from artifact and connection metadata."""

from typing import Any


def dbt_dialect(manifest: dict[str, Any]) -> str:
    """dbt-fabric emits adapter_type=fabric; older artifacts keep the Snowflake default."""
    adapter = str((manifest.get("metadata") or {}).get("adapter_type") or "").lower()
    return "tsql" if adapter == "fabric" else "snowflake"


def metabase_dialect(engine: Any) -> str:
    """Fabric's SQL endpoint uses the SQL Server driver (T-SQL)."""
    return "tsql" if str(engine).lower() in {"sqlserver", "mssql", "fabric"} else "snowflake"
