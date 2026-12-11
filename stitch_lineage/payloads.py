"""Raw Metabase payload bundle shared by io/ (producer) and resolve/ (consumer).

Lives outside both packages on purpose: resolve/ must never import stitch_lineage.io
(seam rule, SPEC.md section 4), yet both sides need the same type for the handoff.
All payloads are untransformed API responses -- resolution logic belongs in
resolve/metabase.py, not here.
"""

from typing import Any

from pydantic import BaseModel, Field


class MetabasePayload(BaseModel):
    """Everything `stitch build` needs from Metabase, exactly as the API returned it.

    Produced by io.metabase_client.MetabaseClient.fetch_all (which also snapshots the
    same payloads to .stitch/cache/{timestamp}/ per SPEC.md section 7.2), consumed by
    resolve.metabase.resolve_metabase.

    Fields:
      metabase_version:  from the session/properties endpoint, copied into the graph header.
      databases:         GET /api/database -- only the configured warehouse databases.
      database_metadata: GET /api/database/:id/metadata?include_hidden=true, keyed by
                         database id -- the field_id <-> schema.table.column map.
      cards:             active and archived GET /api/card lists (each with dataset_query,
                         collection_id, creator, archived).
      dashboards:        active and archived GET /api/dashboard/:id payloads (dashcards
                         included); listing summaries when an older instance refuses
                         archived dashboard details.
      collections:       active and archived GET /api/collection lists, for filtering.
      snippets:          GET /api/native-query-snippet -- the SQL behind a
                         `{{snippet: name}}` tag in a native card. Empty when the
                         instance does not expose the endpoint; a native card using an
                         unavailable snippet degrades rather than failing the build.
    """

    metabase_version: str | None = None
    databases: list[dict[str, Any]] = Field(default_factory=list)
    database_metadata: dict[int, dict[str, Any]] = Field(default_factory=dict)
    cards: list[dict[str, Any]] = Field(default_factory=list)
    dashboards: list[dict[str, Any]] = Field(default_factory=list)
    collections: list[dict[str, Any]] = Field(default_factory=list)
    snippets: list[dict[str, Any]] = Field(default_factory=list)


class PowerBIDatabaseMapping(BaseModel):
    server: str
    database: str
    dbt_database: str
    table_prefix: str = ""
    # The admin scan contains semantic column display names, not physical column
    # identities. Opt in only for datasets known to preserve those names.
    assume_name_preserving_columns: bool = False


class PowerBITableMapping(BaseModel):
    dataset_id: str
    table: str
    dbt_model: str
    # Semantic column -> physical dbt column. Empty map asserts name-preserving columns;
    # nonempty map binds only the reviewed columns named here.
    columns: dict[str, str] = Field(default_factory=dict)
