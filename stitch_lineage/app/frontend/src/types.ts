// TypeScript mirror of stitch_lineage/graph/schema.py (graph.json schema_version 1).

export type NodeType = 'source' | 'model' | 'column' | 'mb_field' | 'mb_card' | 'mb_dashboard' | 'pbi_field' | 'pbi_dataset' | 'pbi_report' | 'pbi_dashboard'

export type EdgeType =
  | 'references'
  | 'feeds'
  | 'binds_to'
  | 'consumed_by'
  | 'appears_on'
  | 'relates_to'

export type Confidence = 'exact' | 'parsed' | 'inferred' | 'fuzzy' | 'declared' | 'validated'

/** Where a column's data_type came from -- the waterfall in resolve/types.py (#149). */
export type DataTypeSource = 'catalog' | 'metabase' | 'inferred'

export interface GraphNode {
  node_id: string
  node_type: NodeType
  name: string
  database?: string | null
  schema?: string | null
  table?: string | null
  column?: string | null
  data_type?: string | null
  /** Absent whenever data_type is: no type means no provenance to report. */
  data_type_source?: DataTypeSource | null
  description?: string | null
  owner?: string | null
  properties: Record<string, unknown>
}

export interface GraphEdge {
  from: string
  to: string
  edge_type: EdgeType
  confidence: Confidence
  evidence: Record<string, unknown>
}

export interface Coverage {
  models_bound?: number
  models_total?: number
  /** Models config kept out of the bind denominator (metabase.exclude_packages/models). */
  models_excluded?: number
  mbql_cards_resolved?: number
  mbql_cards_total?: number
  native_cards_resolved?: number
  native_cards_total?: number
  dashboards?: number
  dashboards_total?: number
  powerbi_datasets?: number
  powerbi_reports?: number
  powerbi_dashboards?: number
  powerbi_fields?: number
  powerbi_fields_bound?: number
  powerbi_unresolved?: string[]
  columns_traced?: number
  columns_total?: number
  columns_inferred?: number
  unbound_models?: string[]
  unresolved_cards?: number[]
  untraced_columns?: string[]
  identifier_conflicts?: string[]
  dangling_relationships?: string[]
}

export interface StitchGraph {
  schema_version: number
  generated_at?: string | null
  dbt_invocation_id?: string | null
  metabase_version?: string | null
  coverage?: Coverage
  nodes: GraphNode[]
  edges: GraphEdge[]
}

/** GET /api/meta body; also inlined as window.__STITCH_META__ in static export. */
export interface StitchMeta {
  mend_enabled?: boolean
  metabase_url: string | null
  generated_at: string | null
  schema_version: number
  /** Routing prefixes hidden from model display names (serve.strip_model_prefixes). */
  strip_model_prefixes?: string[]
  /**
   * Per-database `metabase.databases[].table_prefix` values. Binding strips them to
   * match dev-target artifacts against a prod-pointed Metabase; the app hides them
   * from the physical names it displays for the same reason (#80).
   */
  table_prefixes?: string[]
  /**
   * Whether this build has the staging API: true under `stitch serve`, false in
   * a static export, absent on a serve that predates the flag (probe instead).
   */
  staging_enabled?: boolean
  /**
   * Whether this build can run `stitch apply` (#72): a serve with a stitch.yml to
   * apply with. Absent on a serve that predates the flag — probe instead.
   */
  apply_enabled?: boolean
}

declare global {
  interface Window {
    __STITCH_GRAPH__?: StitchGraph
    __STITCH_META__?: StitchMeta
  }
}
