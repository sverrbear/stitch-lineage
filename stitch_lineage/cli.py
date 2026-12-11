"""stitch CLI: thin orchestration over config, io, resolve and graph modules."""

import contextlib
import json
import subprocess
import threading
import webbrowser
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn
from urllib.parse import quote

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from stitch_lineage import __version__
from stitch_lineage import apply as apply_service
from stitch_lineage.app import StitchAppError
from stitch_lineage.config import OutputConfig, StitchConfig, StitchConfigError, load_config
from stitch_lineage.export.jsonl import export_jsonl
from stitch_lineage.export.static_site import export_site
from stitch_lineage.graph.dead import dead_report, format_dead_report
from stitch_lineage.graph.impact import (
    ColumnDiff,
    ColumnLookup,
    column_blast_radius,
    format_blast_radius,
    format_build_summary,
    format_github_comment,
    format_slack_comment,
    impact_from_graphs,
    impact_json,
    resolve_column_ref,
)
from stitch_lineage.graph.onboarding import first_impact_column
from stitch_lineage.graph.schema import (
    POWERBI_NODE_TYPES,
    Coverage,
    EdgeType,
    Graph,
    NodeType,
)
from stitch_lineage.graph.search import search as search_graph
from stitch_lineage.init_wizard import ConsolePrompter, StitchInitError, run_init
from stitch_lineage.io import credentials, git
from stitch_lineage.io.artifacts import StitchArtifactError, load_catalog, load_manifest
from stitch_lineage.io.dbt_runner import StitchDbtRunnerError, run_docs_generate
from stitch_lineage.io.graph_store import (
    graphs_semantically_equal,
    previous_graph_path,
    read_graph,
    snapshot_previous,
    write_graph,
)
from stitch_lineage.io.history_store import (
    HistoryEntry,
    clear_snapshots,
    history_dir,
    load_snapshot,
    read_entries,
    resolve_baseline,
    store_snapshot,
)
from stitch_lineage.io.mend_store import MendStoreError, plan_path, read_plan, write_plan
from stitch_lineage.io.metabase_client import MetabaseAPIError, MetabaseClient, load_cached
from stitch_lineage.io.powerbi_client import PowerBIAPIError, PowerBIClient, load_scan
from stitch_lineage.io.slack_webhook import SlackWebhookError, post_message, split_message
from stitch_lineage.io.staged_store import (
    DESCRIPTIONS_FILENAME,
    STAGED_FILENAME,
    StagedRelationship,
    StagedStoreError,
)
from stitch_lineage.mend.apply import apply_plan
from stitch_lineage.mend.models import MendAction
from stitch_lineage.mend.plan import affected_card_ids
from stitch_lineage.mend.plan import build_plan as build_mend_plan
from stitch_lineage.mend.render import format_plan, format_summary_slack, format_summary_text
from stitch_lineage.payloads import MetabasePayload
from stitch_lineage.resolve.bind import bind
from stitch_lineage.resolve.dbt import TRACE_REASON_LABELS, compiled_model_counts, resolve_dbt
from stitch_lineage.resolve.metabase import resolve_metabase
from stitch_lineage.resolve.powerbi import bind_powerbi, resolve_powerbi
from stitch_lineage.resolve.types import TypeWaterfallResult, apply_type_waterfall
from stitch_lineage.write.yaml_writer import WritePlan

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="dbt lineage across Metabase and Power BI.",
)
console = Console()
# provenance and other commentary go to stderr so stdout stays exactly the payload
# (`impact --format github-comment` is piped into a PR comment)
err_console = Console(stderr=True)

ConfigOpt = Annotated[
    Path | None, typer.Option("--config", help="Path to stitch.yml (default: ./stitch.yml).")
]

_MB_NODE_TYPES = (NodeType.MB_FIELD, NodeType.MB_CARD, NodeType.MB_DASHBOARD)
_MB_EDGE_TYPES = (EdgeType.CONSUMED_BY, EdgeType.APPEARS_ON)

# where a helper sends its running commentary: plain stderr, or the live display's console
Note = Callable[[str], None]


# the live stage progress, so anything printing to `console` can tear it down first
_active_progress: Progress | None = None


def _stop_active_progress() -> None:
    """The progress display renders on its own stderr console, so a message printed to
    `console` while it is live comes out garbled -- stop it before printing."""
    if _active_progress is not None:
        _active_progress.stop()


def _fail(message: str) -> NoReturn:
    _stop_active_progress()
    console.print(f"[red]error:[/red] {message}")
    raise typer.Exit(code=1)


def _load_config_or_fail(path: Path) -> StitchConfig:
    try:
        return load_config(path)
    except StitchConfigError as exc:
        _fail(str(exc))


def _resolve_config(config: Path | None) -> Path:
    """Default config lookup tolerates a missing ./stitch.yml (commands that only read
    graph.json fall back to .stitch/); an explicitly passed --config must exist."""
    if config is None:
        return Path("stitch.yml")
    if not config.is_file():
        _fail(f"config file not found: {config}")
    return config


def _target_path(config: Path, cfg: StitchConfig) -> Path:
    return config.parent / cfg.dbt.project_dir / cfg.dbt.target_path


def _output_dir(config: Path, cfg: StitchConfig) -> Path:
    return config.parent / cfg.output.dir


def _graph_path(config: Path) -> Path:
    if config.is_file():
        cfg = _load_config_or_fail(config)
        return _output_dir(config, cfg) / "graph.json"
    return Path(".stitch") / "graph.json"


def _graph_path_or_fail(path: Path) -> Path:
    if not path.is_file():
        _fail(f"graph not found at {path} -- run 'stitch build' first")
    return path


def _read_graph_or_fail(path: Path) -> Graph:
    return read_graph(_graph_path_or_fail(path))


def _metabase_url(config: Path) -> str | None:
    """Base URL for Metabase deep links -- None when there is no config or the
    ${VAR} reference did not resolve. The URL is not a secret, so a literal is fine."""
    if not config.is_file():
        return None
    mb = _load_config_or_fail(config).metabase
    url = mb.url if mb else None
    return url if url and "${" not in url else None


def _strip_model_prefixes(config: Path) -> list[str]:
    """Routing prefixes the app hides from model display names (serve.strip_model_prefixes)."""
    if not config.is_file():
        return []
    return _load_config_or_fail(config).serve.strip_model_prefixes


def _table_prefixes(config: Path) -> list[str]:
    """The per-database metabase.databases[].table_prefix values, for display (#80).

    Binding already strips these so dev-target artifacts (sis_fct_matches) match a
    prod-pointed Metabase (fct_matches); the app hides them from the physical names it
    SHOWS for the same reason. An unresolved ${VAR} is dropped rather than shown.
    """
    if not config.is_file():
        return []
    cfg = _load_config_or_fail(config)
    mappings = [
        *(cfg.metabase.databases if cfg.metabase else []),
        *(cfg.powerbi.databases if cfg.powerbi else []),
    ]
    prefixes = (db.table_prefix for db in mappings if db.table_prefix)
    return list(dict.fromkeys(prefix for prefix in prefixes if "${" not in prefix))


def _require_metabase_env(
    cfg: StitchConfig, command: str = "stitch", *, dbt_only_alternative: bool = False
) -> None:
    """Fail with actionable copy unless every ${ENV_VAR} in the metabase section resolved.

    Single source of the missing-env error text: `build` calls it up front so a run that
    will hit the API dies before any work, and _metabase_client() guards every other
    command that talks to Metabase.
    """
    if cfg.metabase is None:
        _fail("Metabase is not configured in stitch.yml")
    credentials.restore_api_key(cfg)
    try:
        cfg.metabase.require_env()
    except StitchConfigError as exc:
        pronoun = "them" if len(dict.fromkeys(cfg.metabase.missing_env)) > 1 else "it"
        _stop_active_progress()
        console.print(f"[red]error:[/red] {exc}", soft_wrap=True)
        console.print(f"  {command} needs {pronoun} to call the Metabase API.", soft_wrap=True)
        console.print(
            f"  fix: run 'stitch init' to reconnect, or set {pronoun} in your environment "
            f"(create a key in Metabase: "
            f"Admin settings -> Authentication -> API keys){',' if dbt_only_alternative else '.'}",
            soft_wrap=True,
        )
        if dbt_only_alternative:
            console.print(
                f"  or run '{command} --no-metabase' for a dbt-only graph.", soft_wrap=True
            )
        raise typer.Exit(code=1) from None


def _metabase_client(cfg: StitchConfig, cache_dir: Path | None = None) -> MetabaseClient:
    _require_metabase_env(cfg)
    return MetabaseClient(
        cfg.metabase.url,
        cfg.metabase.api_key,
        cache_dir=cache_dir,
        min_version=cfg.metabase.min_version,
        retain=cfg.output.retain_cache_runs,
    )


def _stage_progress() -> Progress:
    """Per-stage progress for the long commands. Renders to stderr so stdout stays clean
    for piping; transient so nothing lingers after the summary prints.

    A non-terminal stderr renders nothing at all (Rich skips a transient live display it
    cannot repaint), which is what keeps redirected runs free of spinner debris.

    redirect_stdout is off deliberately. Rich's default hijacks `sys.stdout` for the whole
    live region whenever its own console is a terminal -- so with stderr on a tty and stdout
    piped (`stitch mend --apply > log.txt`), everything written to stdout would be rerouted
    to the terminal and the file would come out empty. Anything that must reach stdout while
    a stage is live goes through _paused_echo() instead.
    """
    return Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=Console(stderr=True),
        transient=True,
        redirect_stdout=False,
    )


@contextlib.contextmanager
def _live_progress() -> Iterator[Progress]:
    """Run a stage progress display while registering it for _stop_active_progress()."""
    global _active_progress
    progress = _stage_progress()
    _active_progress = progress
    try:
        with progress:
            yield progress
    finally:
        _active_progress = None


def _stderr_note(line: str) -> None:
    """Commentary on stderr -- where it goes whenever no live stage is running."""
    err_console.print(line, soft_wrap=True)


def _progress_note(progress: Progress) -> Note:
    """The same commentary, routed through the live display's own console so Rich repaints
    the spinner around it instead of letting the two land on the same line."""

    def note(line: str) -> None:
        progress.console.print(line, soft_wrap=True)

    return note


def _paused_echo(progress: Progress) -> Callable[[str], None]:
    """Print to stdout from inside a live stage without the two garbling each other.

    Commentary belongs on the progress console (same stream, cleanly interleaved), but
    `mend --apply`'s diffs are stdout payload and have to stay there. Tearing the live
    region down around each write -- the same move _stop_active_progress() makes before an
    error -- keeps `mend --apply > log.txt` byte-for-byte what it was before the spinner.
    """

    def echo(line: str) -> None:
        progress.stop()
        typer.echo(line)
        progress.start()

    return echo


def _version_callback(value: bool) -> None:
    if value:
        console.print(__version__)
        raise typer.Exit()


@app.callback()
def _main(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Show version."),
    ] = False,
) -> None:
    """stitch: dbt <-> Metabase column lineage."""


# above this share of bindings, a case-only mismatch is the warehouse's identifier
# casing (Snowflake upper-cases unquoted names), not something a user can act on
_CASE_MISMATCH_NORM_SHARE = 0.9


def _print_type_sources(result: TypeWaterfallResult) -> None:
    """One line for the type waterfall: how many columns each source answered for.

    Printed even when everything came from the catalog, because the number that matters
    to anyone reading it is the one still unknown -- and a line that only appears when
    the news is good is a line nobody learns to look for.
    """
    typed = result.from_catalog + result.from_metabase + result.from_inferred
    total = typed + result.unknown
    if not total:
        return
    sources = [f"{result.from_catalog} catalog"]
    if result.from_metabase:
        sources.append(f"{result.from_metabase} Metabase")
    if result.from_inferred:
        sources.append(f"{result.from_inferred} inferred")
    if result.unknown:
        sources.append(f"{result.unknown} unknown")
    console.print(f"{'column types':<20} {typed}/{total} typed   ({', '.join(sources)})")


def _uncompiled_models_warning(compiled: int, uncompiled: int) -> str | None:
    """The one sentence `build` and `doctor` both say about parse-only artifacts (#97).

    None when every model carries compiled SQL, which is the ordinary case and needs no
    line. Otherwise it names the count and the fix, because the coverage row alone
    reports this as `0/2385 columns traced` -- reading as a claim about SQL stitch could
    not parse, when nothing was ever handed to the parser.
    """
    total = compiled + uncompiled
    if not uncompiled or not total:
        return None
    scope = (
        f"none of the {total} dbt models carry compiled SQL: these artifacts are "
        "parse-only, so nothing could be traced"
        if uncompiled == total
        else f"{uncompiled} of {total} dbt models carry no compiled SQL, "
        "so their columns could not be traced"
    )
    return f"{scope} -- re-run 'dbt docs generate' without --no-compile"


def _print_coverage(
    coverage: Coverage,
    metabase_side: bool,
    case_mismatch_count: int,
    bindings_total: int = 0,
) -> None:
    def row(label: str, value: str) -> None:
        console.print(f"{label:<20} {value}", soft_wrap=True)

    if metabase_side:
        qualifiers = []
        if coverage.unbound_models:
            qualifiers.append(
                f"{len(coverage.unbound_models)} unmatched -> stitch doctor --unbound"
            )
        if coverage.models_excluded:
            # the denominator is a claim about what we expected to find, so say
            # out loud when config narrowed it (metabase.exclude_packages/models)
            qualifiers.append(f"{coverage.models_excluded} excluded by config")
        unmatched = f"   ({', '.join(qualifiers)})" if qualifiers else ""
        row("models bound", f"{coverage.models_bound}/{coverage.models_total}{unmatched}")
        row("MBQL cards", f"{coverage.mbql_cards_resolved}/{coverage.mbql_cards_total}")
        native_note = "   parsed" if coverage.native_cards_total else ""
        row(
            "native SQL cards",
            f"{coverage.native_cards_resolved}/{coverage.native_cards_total}{native_note}",
        )
        row("dashboards", f"{coverage.dashboards}/{coverage.dashboards_total}")
    notes = []
    if coverage.columns_inferred:
        # the share, not just the count: 1,329 inferred reads as a footnote until you
        # know it is more than half of everything traced (#119)
        share = (
            f", {round(coverage.columns_inferred / coverage.columns_traced * 100)}% of traced"
            if coverage.columns_traced
            else ""
        )
        notes.append(f"{coverage.columns_inferred} inferred via star-expansion{share}")
    if coverage.untraced_columns:
        notes.append(f"{len(coverage.untraced_columns)} unresolved -> stitch doctor --untraced")
    suffix = f"   ({', '.join(notes)})" if notes else ""
    row(
        "dbt column lineage",
        f"{coverage.columns_traced}/{coverage.columns_total} columns traced{suffix}",
    )
    if coverage.identifier_conflicts:
        console.print(
            f"warning: {len(coverage.identifier_conflicts)} Fabric identifier conflicts omitted "
            "from lineage -> stitch doctor --untraced",
            soft_wrap=True,
        )
    uncompiled_warning = _uncompiled_models_warning(
        coverage.models_compiled, coverage.models_uncompiled
    )
    if uncompiled_warning:
        console.print(f"warning: {uncompiled_warning}", soft_wrap=True)
    if coverage.seed_snapshot_dependencies:
        console.print(
            f"note: {coverage.seed_snapshot_dependencies} seed/snapshot dependencies "
            "not represented",
            soft_wrap=True,
        )
    if coverage.dangling_relationships:
        row("dangling relationships", str(len(coverage.dangling_relationships)))
        for item in coverage.dangling_relationships:
            console.print(f"    {item}", soft_wrap=True)
    if case_mismatch_count:
        if bindings_total and case_mismatch_count / bindings_total > _CASE_MISMATCH_NORM_SHARE:
            console.print(
                f"note: {case_mismatch_count}/{bindings_total} column bindings matched on a "
                "case-only mismatch -- warehouse identifier casing, nothing to fix",
                soft_wrap=True,
            )
        else:
            console.print(
                f"warning: {case_mismatch_count} column bindings matched on a case-only mismatch",
                soft_wrap=True,
            )
    if coverage.unverified_field_count:
        console.print(
            f"warning: {coverage.unverified_field_count} Metabase fields left unbound -- "
            "exact dbt columns could not be verified "
            "(check identifiers and run 'dbt docs generate')",
            soft_wrap=True,
        )


@app.command()
def build(
    config: ConfigOpt = None,
    no_metabase: Annotated[
        bool,
        typer.Option(
            "--no-metabase", help="Offline build: rebind BI metadata from the existing graph."
        ),
    ] = False,
    no_powerbi: Annotated[
        bool,
        typer.Option(
            "--no-powerbi", help="Reuse Power BI metadata from the existing graph without scanning."
        ),
    ] = False,
    check: Annotated[
        bool,
        typer.Option("--check", help="Compare against the committed graph.json; exit 1 on drift."),
    ] = False,
    docs: Annotated[
        bool | None,
        typer.Option(
            "--docs/--no-docs",
            help="Run 'dbt docs generate' first (overrides dbt.auto_docs either way).",
        ),
    ] = None,
    infer_types: Annotated[
        bool,
        typer.Option(
            "--infer-types",
            help="Infer types for columns no catalog or Metabase field could type (sqlglot).",
        ),
    ] = False,
) -> None:
    """Resolve dbt artifacts and configured BI sources into .stitch/graph.json."""
    _run_build(
        config=config,
        no_metabase=no_metabase,
        no_powerbi=no_powerbi,
        check=check,
        docs=docs,
        infer_types=infer_types,
    )


def _run_build(
    *,
    config: Path | None,
    no_metabase: bool = False,
    no_powerbi: bool = False,
    check: bool = False,
    docs: bool | None = None,
    infer_types: bool = False,
) -> None:
    """The build pipeline itself, so `stitch apply --build` runs it instead of half of it.

    Same semantics as the command in every respect -- `docs=None` means "honour
    dbt.auto_docs" -- because it IS the command's body.
    """
    config = _resolve_config(config)
    cfg = _load_config_or_fail(config)
    if cfg.metabase and not no_metabase:
        # this run will call the API: fail now, not after docs generate and minutes of tracing
        _require_metabase_env(cfg, "stitch build", dbt_only_alternative=True)
    # --no-metabase historically means an offline CI build; preserve that contract.
    skip_powerbi = no_powerbi or no_metabase
    if cfg.powerbi:
        try:
            # Reusing a scan skips acquisition only: binding still needs the current
            # database/table mappings. Never overwrite a graph with unresolved mappings.
            cfg.powerbi.require_mapping_env()
            if not skip_powerbi:
                cfg.powerbi.require_env()
        except StitchConfigError as exc:
            _fail(str(exc))
    target_path = _target_path(config, cfg)
    out_dir = _output_dir(config, cfg)
    graph_path = out_dir / "graph.json"
    database_map = [
        (db.metabase_name, db.dbt_database, db.table_prefix)
        for db in (cfg.metabase.databases if cfg.metabase else [])
    ]

    if cfg.dbt.auto_docs if docs is None else docs:
        console.print("running dbt docs generate...")
        try:
            run_docs_generate(config.parent / cfg.dbt.project_dir, cfg.dbt.docs_args)
        except StitchDbtRunnerError as exc:
            _fail(str(exc))

    dbt_only_note: str | None = None
    with _live_progress() as progress:
        load_task = progress.add_task("loading artifacts", total=1)
        try:
            manifest = load_manifest(target_path)
            catalog = load_catalog(target_path)
        except StitchArtifactError as exc:
            _fail(str(exc))
        progress.update(load_task, completed=1)

        trace_task = progress.add_task("tracing column lineage", total=None)
        dbt_res = resolve_dbt(
            manifest,
            catalog,
            fk_meta_keys=cfg.relationships.fk_meta_keys,
            cardinality_meta_key=cfg.relationships.cardinality_meta_key,
            on_progress=lambda done, total: progress.update(
                trace_task, completed=done, total=total
            ),
            infer_types=infer_types,
        )

        nodes = list(dbt_res.nodes)
        edges = list(dbt_res.edges)
        coverage_fields: dict[str, Any] = {
            "columns_traced": dbt_res.columns_traced,
            "columns_total": dbt_res.columns_total,
            "columns_inferred": dbt_res.columns_inferred,
            "untraced_columns": dbt_res.untraced_columns,
            "identifier_conflicts": dbt_res.identifier_conflicts,
            "dangling_relationships": dbt_res.dangling_relationships,
            "seed_snapshot_dependencies": dbt_res.seed_snapshot_dependencies,
            "models_compiled": dbt_res.models_compiled,
            "models_uncompiled": dbt_res.models_uncompiled,
        }
        metabase_version: str | None = None
        metabase_side = cfg.metabase is not None
        case_mismatch_count = 0
        bindings_total = 0

        if cfg.metabase is None:
            pass
        elif no_metabase:
            # SPEC section 10: reuse the committed baseline's Metabase side; the dbt side
            # changed, so binding must re-run against the reused mb_field nodes.
            baseline = read_graph(graph_path) if graph_path.is_file() else None
            mb_nodes = (
                [n for n in baseline.nodes if n.node_type in _MB_NODE_TYPES] if baseline else []
            )
            mb_field_nodes = [n for n in mb_nodes if n.node_type is NodeType.MB_FIELD]
            if not mb_field_nodes:
                # a dbt-only baseline is as useless for reuse as no baseline at all
                metabase_side = False
                missing = (
                    "no existing graph.json"
                    if baseline is None
                    else f"existing {graph_path} has no Metabase side"
                )
                dbt_only_note = (
                    f"note: {missing} -- building a dbt-only graph "
                    "(run a full 'stitch build' to add the Metabase side)"
                )
            else:
                bind_task = progress.add_task("binding", total=1)
                bind_res = bind(
                    nodes,
                    mb_field_nodes,
                    database_map,
                    exclude_packages=cfg.metabase.exclude_packages,
                    exclude_models=cfg.metabase.exclude_models,
                )
                progress.update(bind_task, completed=1)
                nodes.extend(mb_nodes)
                mb_ids = {n.node_id for n in mb_nodes}
                edges.extend(
                    e
                    for e in baseline.edges
                    if e.edge_type in _MB_EDGE_TYPES and e.from_ in mb_ids and e.to in mb_ids
                )
                edges.extend(bind_res.edges)
                metabase_version = baseline.metabase_version
                case_mismatch_count = bind_res.case_mismatch_count
                bindings_total = len(bind_res.edges)
                coverage_fields.update(
                    models_bound=bind_res.models_bound,
                    models_total=bind_res.models_total,
                    models_excluded=bind_res.models_excluded,
                    unbound_models=bind_res.unbound_models,
                    unverified_field_count=bind_res.unverified_field_count,
                    mbql_cards_resolved=baseline.coverage.mbql_cards_resolved,
                    mbql_cards_total=baseline.coverage.mbql_cards_total,
                    native_cards_resolved=baseline.coverage.native_cards_resolved,
                    native_cards_total=baseline.coverage.native_cards_total,
                    dashboards=baseline.coverage.dashboards,
                    dashboards_total=baseline.coverage.dashboards_total,
                    unresolved_cards=baseline.coverage.unresolved_cards,
                    unresolved_field_refs=baseline.coverage.unresolved_field_refs,
                )
        else:
            client = _metabase_client(cfg, cache_dir=out_dir / "cache")
            fetch_task = progress.add_task("fetching Metabase", total=1)
            try:
                payload = client.fetch_all([db.metabase_name for db in cfg.metabase.databases])
            except MetabaseAPIError as exc:
                _fail(str(exc))
            progress.update(fetch_task, completed=1)

            cards_task = progress.add_task("resolving cards", total=None)
            mb_res = resolve_metabase(
                payload,
                cfg.metabase.exclude_collections,
                cfg.metabase.include_schemas,
                on_progress=lambda done, total: progress.update(
                    cards_task, completed=done, total=total
                ),
            )
            bind_task = progress.add_task("binding", total=1)
            bind_res = bind(
                nodes,
                [n for n in mb_res.nodes if n.node_type is NodeType.MB_FIELD],
                database_map,
                exclude_packages=cfg.metabase.exclude_packages,
                exclude_models=cfg.metabase.exclude_models,
            )
            progress.update(bind_task, completed=1)
            nodes.extend(mb_res.nodes)
            edges.extend(mb_res.edges)
            edges.extend(bind_res.edges)
            metabase_version = payload.metabase_version
            case_mismatch_count = bind_res.case_mismatch_count
            bindings_total = len(bind_res.edges)
            coverage_fields.update(
                models_bound=bind_res.models_bound,
                models_total=bind_res.models_total,
                models_excluded=bind_res.models_excluded,
                unbound_models=bind_res.unbound_models,
                unverified_field_count=bind_res.unverified_field_count,
                mbql_cards_resolved=mb_res.mbql_cards_resolved,
                mbql_cards_total=mb_res.mbql_cards_total,
                native_cards_resolved=mb_res.native_cards_resolved,
                native_cards_total=mb_res.native_cards_total,
                dashboards=mb_res.dashboards,
                dashboards_total=mb_res.dashboards_total,
                unresolved_cards=mb_res.unresolved_cards,
                unresolved_field_refs=mb_res.unresolved_field_refs,
            )

        if cfg.powerbi:
            pbi_task = progress.add_task("resolving Power BI", total=1)
            if skip_powerbi:
                baseline = read_graph(graph_path) if graph_path.is_file() else None
                pbi_nodes = (
                    [n for n in baseline.nodes if n.node_type in POWERBI_NODE_TYPES]
                    if baseline
                    else []
                )
                pbi_ids = {n.node_id for n in pbi_nodes}
                pbi_edges = (
                    [e for e in baseline.edges if e.from_ in pbi_ids and e.to in pbi_ids]
                    if baseline
                    else []
                )
                if not pbi_nodes:
                    dbt_only_note = (dbt_only_note or "") + (
                        "\nnote: no existing Power BI metadata -- run a full 'stitch build'"
                    )
            else:
                try:
                    workspaces = (
                        load_scan(config.parent / cfg.powerbi.scan_file)
                        if cfg.powerbi.scan_file
                        else PowerBIClient(cfg.powerbi).fetch_all()
                    )
                except PowerBIAPIError as exc:
                    _fail(str(exc))
                pbi_nodes, pbi_edges = resolve_powerbi(workspaces)
            pbi_res = bind_powerbi(
                nodes, pbi_nodes, pbi_edges, cfg.powerbi.databases, cfg.powerbi.tables
            )
            nodes.extend(pbi_res.nodes)
            edges.extend(pbi_res.edges)
            coverage_fields.update(pbi_res.coverage)
            progress.update(pbi_task, completed=1)

        # after binding: step 2 of the waterfall reads the binds_to edges just produced
        types_task = progress.add_task("resolving types", total=1)
        type_res = apply_type_waterfall(nodes, edges, dbt_res.inferred_types)
        nodes = type_res.nodes
        progress.update(types_task, completed=1)

        graph = Graph(
            generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            dbt_invocation_id=manifest.get("metadata", {}).get("invocation_id"),
            metabase_version=metabase_version,
            coverage=Coverage(**coverage_fields),
            nodes=nodes,
            edges=edges,
        )

        drifted = False
        previous: Graph | None = None
        history_note: str | None = None
        if check:
            if not graph_path.is_file():
                _fail(f"no committed graph at {graph_path} to check against -- run 'stitch build'")
            drifted = not graphs_semantically_equal(read_graph(graph_path), graph)
        else:
            write_task = progress.add_task("writing graph", total=1)
            # asked before anything under .stitch/ is written: writing graph.json (or the
            # graph.prev.json snapshot below) would itself look like a dirty tree in a
            # repo that tracks .stitch/
            head, dirty = _git_head_state(config.parent)
            previous = snapshot_previous(graph_path)
            write_graph(graph, graph_path)
            history_note = _store_history_snapshot(
                graph, history_dir(out_dir), head, dirty, cfg.output.history_retention
            )
            progress.update(write_task, completed=1)

    # everything below prints after the transient progress display has stopped
    if dbt_only_note:
        console.print(dbt_only_note)
    if check:
        if drifted:
            console.print(
                f"[red]drift:[/red] {graph_path} is stale -- "
                "run 'stitch build' and commit the result"
            )
            raise typer.Exit(code=1)
        console.print("graph.json is up to date")
        return
    console.print(f"wrote {graph_path} ({len(nodes)} nodes, {len(edges)} edges)")
    _print_coverage(graph.coverage, metabase_side, case_mismatch_count, bindings_total)
    if cfg.powerbi:
        c = graph.coverage
        console.print(f"Power BI fields      {c.powerbi_fields_bound}/{c.powerbi_fields} bound")
        console.print(
            f"Power BI assets      {c.powerbi_datasets} semantic models, "
            f"{c.powerbi_reports} reports, {c.powerbi_dashboards} dashboards"
        )
        if c.powerbi_unresolved:
            console.print(
                f"warning: {len(c.powerbi_unresolved)} Power BI coverage gaps "
                "-> stitch doctor --powerbi"
            )
    _print_type_sources(type_res)
    if previous is not None and not (
        previous.coverage.identifier_conflicts or graph.coverage.identifier_conflicts
    ):
        summary = format_build_summary(*impact_from_graphs(previous, graph))
        if summary:
            console.print(summary, soft_wrap=True)
    if history_note:
        console.print(history_note, soft_wrap=True)


def _git_head_state(repo_dir: Path) -> tuple[str | None, bool]:
    """(HEAD sha, working tree is dirty). (None, False) outside a git repo."""
    head = git.head_sha(repo_dir)
    return (head, git.is_dirty(repo_dir)) if head else (None, False)


def _store_history_snapshot(
    graph: Graph, directory: Path, head: str | None, dirty: bool, retention: int
) -> str | None:
    """Keep this build's graph as the baseline for HEAD; return the line to print.

    Only clean trees are stored: a snapshot taken with uncommitted changes describes the
    working tree rather than the commit, and would silently report "no impact" when later
    used as the baseline for exactly those changes. Nothing here can fail a build.
    """
    if retention <= 0:
        # turning history off reclaims the disk on the next build, dirty tree or not
        clear_snapshots(directory)
        return None
    if head is None:
        return None
    if dirty:
        return (
            "history: no snapshot stored -- the working tree has uncommitted changes "
            "(baselines are keyed by commit)"
        )
    entry = store_snapshot(directory, head, graph, retention=retention)
    if entry is None:
        return None
    kept = len(read_entries(directory))
    return f"history: stored baseline for {entry.short_sha} ({kept}/{retention} kept)"


def _history_baseline(base: str, graph_path: Path, *, note: Note = _stderr_note) -> Graph | None:
    """The stored snapshot for `base`, if this repo has one. None -> use the committed baseline.

    A snapshot that does not decompress is treated as absent: it is a cache, and falling
    through to git is a better answer than an error about a file the user never made.
    """
    hit = resolve_baseline(graph_path.parent, history_dir(graph_path.parent), base)
    if hit is None:
        return None
    try:
        graph = load_snapshot(history_dir(graph_path.parent), hit.sha)
    except (ValueError, OSError):
        return None
    note(hit.provenance)
    return graph


def _baseline_graph(base: str, graph_path: Path, *, note: Note = _stderr_note) -> Graph:
    """The baseline for `--base <ref>`: the local SHA-keyed history first (issue #87),
    then the graph.json committed on that ref."""
    local = _history_baseline(base, graph_path, note=note)
    if local is not None:
        return local
    # Match local history: --config may point into another repo, so the caller's
    # current directory must not decide which repository owns the baseline ref.
    repo_cwd = graph_path.resolve().parent
    ref_path = graph_path.as_posix()
    toplevel = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=repo_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if toplevel.returncode == 0:
        with contextlib.suppress(ValueError):
            resolved = graph_path.resolve().relative_to(Path(toplevel.stdout.strip()).resolve())
            ref_path = resolved.as_posix()
    result = subprocess.run(
        ["git", "show", f"{base}:{ref_path}"],
        cwd=repo_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        # "path missing at ref" gets an actionable message; bad refs / not-a-repo
        # keep the raw git stderr, which already names the real problem.
        if "exists on disk, but not in" in stderr or "does not exist in" in stderr:
            _stop_active_progress()
            console.print(f"[red]error:[/red] no committed baseline at {base}:{ref_path}")
            console.print(
                "  --base diffs the current build against the graph committed on that ref.",
                soft_wrap=True,
            )
            console.print(
                f"  fix: on the base branch, run 'stitch build' and commit {ref_path} "
                "-- or pass --base <ref> that has one, or drop --base to diff against "
                "your own previous build.",
                soft_wrap=True,
            )
            console.print(
                f"  no local snapshot either: check out {base} with a clean working tree "
                "and run 'stitch build' -- it stores one ('stitch history' lists them).",
                soft_wrap=True,
            )
            raise typer.Exit(code=1)
        _fail(f"could not load the baseline via 'git show {base}:{ref_path}' -- {stderr}")
    note(f"baseline: graph.json committed at {base}:{ref_path}")
    return Graph.model_validate_json(result.stdout)


def _impact_baseline(
    base: str | None, base_file: Path | None, graph_path: Path, *, note: Note = _stderr_note
) -> Graph:
    """--base-file, then --base <git ref>, then the previous build's snapshot.

    The two local stores answer different questions and neither can stand in for the
    other: graph.prev.json is "the graph my last build overwrote" (any tree, any commit,
    replaced every build), while .stitch/history/<sha>.json.gz is "the graph as of commit
    <sha>" (clean trees only, issue #87) and is reached through --base.

    Every branch names the baseline it chose on stderr, the rule issue #87 introduced:
    with three sources, which one answered is never left to be inferred, and stdout stays
    exactly the payload that `--format github-comment` pipes.
    """
    if base_file is not None:
        if not base_file.is_file():
            _fail(f"baseline file not found: {base_file}")
        try:
            graph = read_graph(base_file)
        except ValueError as exc:
            _fail(f"{base_file} is not a stitch graph -- {exc}")
        note(f"baseline: {base_file}")
        return graph
    if base is not None:
        return _baseline_graph(base, graph_path, note=note)

    previous = previous_graph_path(graph_path)
    if not previous.is_file():
        _stop_active_progress()
        console.print(f"[red]error:[/red] no baseline at {previous}")
        console.print(
            "  every 'stitch build' snapshots the graph it overwrites, so the baseline "
            "appears on your second build.",
            soft_wrap=True,
        )
        console.print(
            "  fix: run 'stitch build' twice -- or pass --base <git-ref> to diff since a "
            "commit ('stitch history'), or --base-file <path> for a baseline you kept.",
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    try:
        graph = read_graph(previous)
    except ValueError as exc:
        _fail(f"{previous} does not parse -- delete it and run 'stitch build' twice ({exc})")
    note(f"baseline: the graph your previous build overwrote ({previous})")
    return graph


def _plain_text(comment: str) -> str:
    lines = []
    for line in comment.splitlines():
        stripped = line.strip()
        if len(stripped) > 1 and stripped.startswith("_") and stripped.endswith("_"):
            line = line.replace(stripped, stripped[1:-1])
        lines.append(line)
    return "\n".join(lines)


def _fail_column_lookup(lookup: ColumnLookup, graph_path: Path) -> NoReturn:
    """Turn a failed column lookup into an actionable error (issue #86)."""
    if lookup.candidates:
        console.print(
            f"[red]error:[/red] '{lookup.query}' matches {len(lookup.candidates)} columns "
            "-- qualify it as model.column:"
        )
        for candidate in lookup.candidates:
            console.print(f"  {candidate.label}")
        raise typer.Exit(code=1)

    if lookup.matched_model:
        console.print(
            f"[red]error:[/red] '{lookup.query}' is a model, not a column "
            "-- name one of its columns:"
        )
    else:
        console.print(f"[red]error:[/red] no column matching '{lookup.query}' in {graph_path}")
    if lookup.suggestions:
        if not lookup.matched_model:
            console.print("  did you mean:")
        for suggestion in lookup.suggestions:
            console.print(f"  {suggestion.label}  [dim]({suggestion.node_type.value})[/dim]")
    console.print(f"  [dim]try 'stitch search {lookup.query}' for a full search.[/dim]")
    raise typer.Exit(code=1)


def _impact_column(graph: Graph, graph_path: Path, query: str, json_output: bool) -> None:
    lookup = resolve_column_ref(graph, query)
    if lookup.node_id is None:
        _fail_column_lookup(lookup, graph_path)
    radius = column_blast_radius(graph, lookup.node_id)
    if json_output:
        typer.echo(json.dumps(radius.model_dump(mode="json"), sort_keys=True))
        return
    typer.echo(format_blast_radius(radius))


@app.command()
def impact(
    base: Annotated[
        str | None,
        typer.Option(
            "--base",
            help="Git ref to diff against: its stored history snapshot, else its "
            "committed graph.json.",
        ),
    ] = None,
    base_file: Annotated[
        Path | None,
        typer.Option("--base-file", help="Path to a graph.json to use as the baseline."),
    ] = None,
    column: Annotated[
        str | None,
        typer.Option(
            "--column",
            help="Blast radius for one column ('model.column' or a node id) over the "
            "current graph -- no baseline needed.",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit the --column blast radius as JSON.")
    ] = False,
    output_format: Annotated[
        str,
        typer.Option(
            "--format",
            help="Output format: text, github-comment, slack, or json (machine-readable "
            "diff -- empty 'columns' means nothing downstream changed).",
        ),
    ] = "text",
    fail_on_impact: Annotated[
        bool,
        typer.Option(
            "--fail-on-impact",
            help="Exit 1 when any column was removed or type-changed.",
        ),
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Diff the current graph against a baseline and walk the downstream blast radius.

    Baselines, in precedence order: --base-file <path>, --base <git-ref>, and otherwise
    .stitch/graph.prev.json -- the graph your previous build overwrote. So a bare
    'stitch impact' answers "what did my last build change, and what does it hit in
    Metabase" with no git ceremony.

    --base resolves locally first: the SHA-keyed snapshot 'stitch build' stored for that
    ref's merge-base with HEAD ('stitch history' lists them), and only then the graph.json
    committed on the ref. The baseline used is printed to stderr.

    --column skips the diff entirely: it walks the current graph.json downstream from one
    column and prints the blast radius, so "what would a change here break" can be asked
    before the edit. That path needs no baseline, no git and no Metabase credentials.
    """
    config = _resolve_config(config)
    if output_format not in ("text", "github-comment", "slack", "json"):
        _fail(
            f"unsupported --format '{output_format}' (expected: text, github-comment, slack, json)"
        )
    graph_path = _graph_path(config)
    if column is not None:
        if output_format != "text":
            _fail(f"--format {output_format} is for the diff path; use --json with --column")
        if base is not None or base_file is not None:
            _fail(
                "--column queries the current graph; it takes no baseline (drop --base/--base-file)"
            )
        graph = _read_graph_or_fail(graph_path)
        if graph.coverage.identifier_conflicts:
            err_console.print(
                "warning: Fabric identifier conflicts may hide downstream lineage; "
                "run stitch doctor --untraced"
            )
        _impact_column(graph, graph_path, column, json_output)
        return
    if json_output:
        _fail("--json requires --column; the diff path uses --format json")
    candidate = _read_graph_or_fail(graph_path)
    baseline = _impact_baseline(base, base_file, graph_path)
    if baseline.coverage.identifier_conflicts or candidate.coverage.identifier_conflicts:
        _fail(
            "cannot safely diff graphs with Fabric identifier conflicts -- "
            "resolve conflicts (stitch doctor --untraced) and rebuild"
        )
    diff, report = impact_from_graphs(baseline, candidate)
    if output_format == "json":
        payload = impact_json(diff, report, baseline).model_dump(mode="json")
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif output_format == "slack":
        typer.echo(format_slack_comment(diff, report, baseline))
    else:
        comment = format_github_comment(diff, report, baseline)
        typer.echo(comment if output_format == "github-comment" else _plain_text(comment))
    if fail_on_impact and (diff.removed or diff.type_changed):
        raise typer.Exit(code=1)


_MEND_FORMATS = ("text", "slack", "github-comment")


def _parse_renames(pairs: list[str]) -> dict[str, str]:
    """--rename old=new, repeatable. Declared only: mend never infers a rename."""
    renames: dict[str, str] = {}
    for pair in pairs:
        old, sep, new = pair.partition("=")
        old, new = old.strip(), new.strip()
        if not sep or not old or not new:
            _fail(
                "--rename expects old=new (e.g. fct_orders.amount=fct_orders.amount_usd), "
                f"got '{pair}'"
            )
        if old in renames:
            _fail(f"--rename names '{old}' twice")
        renames[old] = new
    return renames


def _mend_autonomy(cfg: StitchConfig) -> tuple[list[MendAction], list[str]]:
    """The autonomy dial as the planner wants it. Validation already happened in config.py."""
    actions = [MendAction(action) for action in cfg.mend.auto]
    return actions, list(cfg.mend.notify_only_collections)


def _mend_payload(
    cfg: StitchConfig, out_dir: Path, client: MetabaseClient | None, *, note: Note = _stderr_note
) -> MetabasePayload:
    """The Metabase payload a plan needs: cached from the last build, or fetched fresh.

    A plan needs what no graph carries -- each card's live `dataset_query`, its `updated_at`,
    its collection and its dashcards -- so this is the one part of planning that talks to
    Metabase. `--use-cache` (client None) reuses the payload `stitch build` already wrote,
    which is both the offline path and the honest one in CI, where the build ran minutes ago.
    """
    cache_dir = out_dir / "cache"
    if client is None:
        payload = load_cached(cache_dir)
        if payload is None:
            _fail(
                f"no cached Metabase payload under {cache_dir} -- run 'stitch build' first, "
                "or drop --use-cache to fetch"
            )
        note(f"payload: cached Metabase fetch from {cache_dir}")
        return payload
    try:
        return client.fetch_all([db.metabase_name for db in cfg.metabase.databases])
    except MetabaseAPIError as exc:
        _fail(str(exc))


def _post_slack(cfg: StitchConfig, text: str, *, what: str) -> None:
    """Post to the configured webhook, or say why nothing was posted.

    A missing webhook is not an error: the plan and the summary both print to stdout, and a
    team that has not wired up Slack should still be able to run mend.
    """
    if not cfg.mend.slack_webhook:
        err_console.print(f"slack: no mend.slack_webhook configured -- {what} not posted")
        return
    try:
        cfg.mend.require_env()
    except StitchConfigError as exc:
        _fail(f"{exc} -- mend needs it to post the {what} to Slack")
    try:
        for chunk in split_message(text):
            post_message(cfg.mend.slack_webhook, chunk)
    except SlackWebhookError as exc:
        _fail(str(exc))
    err_console.print(f"slack: {what} posted")


@app.command()
def mend(
    plan_file: Annotated[
        Path | None,
        typer.Argument(
            help="Plan file to apply with --apply (default: .stitch/mend_plan.json).",
        ),
    ] = None,
    make_plan: Annotated[
        bool,
        typer.Option("--plan", help="Build a remediation plan from the impact diff."),
    ] = False,
    do_apply: Annotated[
        bool,
        typer.Option("--apply", help="Apply a plan. THIS WRITES to Metabase."),
    ] = False,
    rename: Annotated[
        list[str] | None,
        typer.Option(
            "--rename",
            help="Declared rename old=new (repeatable), e.g. "
            "fct_orders.amount=fct_orders.amount_usd. Never inferred.",
        ),
    ] = None,
    base: Annotated[
        str | None,
        typer.Option("--base", help="Git ref to diff against, as 'stitch impact --base'."),
    ] = None,
    base_file: Annotated[
        Path | None,
        typer.Option("--base-file", help="Path to a graph.json to use as the baseline."),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Where to write the plan (default: .stitch/mend_plan.json)."),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Plan rendering: text, slack or github-comment."),
    ] = "text",
    use_cache: Annotated[
        bool,
        typer.Option(
            "--use-cache",
            help="Plan from the Metabase payload cached by the last 'stitch build' instead "
            "of fetching.",
        ),
    ] = False,
    slack: Annotated[
        bool,
        typer.Option("--slack/--no-slack", help="Post the notice/summary to mend.slack_webhook."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Apply even to cards edited since the plan was built."),
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Repair the Metabase cards a schema change broke: plan, then apply.

    `stitch mend --plan` diffs the current graph against a baseline (the same baselines
    `stitch impact` accepts), classifies every affected card into exactly one action --
    repoint a declared rename, strip a dead non-essential clause, archive a card whose
    substance is gone, notify a human -- and writes a deterministic plan to
    .stitch/mend_plan.json. Nothing is written to Metabase.

    `stitch mend --apply PLAN` executes it: per card, re-read and skip if a human edited it
    since (--force overrides), snapshot the revision, PUT the rewrite, re-execute the card,
    and attempt rollback if it does not run. Execution does not validate business meaning.
    Archives are not query-validated; dashboard writes can partially fail without reverting
    the card. Rollback can fail and is reported. Every diff it writes is printed; any card
    that ends `failed` exits non-zero.

    The plan IS the dry run -- there is no --dry-run flag because there is nothing it would
    add. Only declared renames (`repoint`) are enabled by default. Opt into `strip` or
    `archive` in stitch.yml if needed. The CURRENT `mend.auto` and
    `mend.notify_only_collections` also restrict saved plans at apply time; --force cannot
    override them. An empty `auto: []` disables every write.
    """
    if make_plan == do_apply:
        _fail("pass exactly one of --plan or --apply")
    if plan_file is not None and not do_apply:
        _fail("a plan file argument only makes sense with --apply")
    config = _resolve_config(config)
    cfg = _load_config_or_fail(config)
    if cfg.metabase is None:
        _fail("stitch mend supports Metabase only; Power BI is read-only")
    out_dir = _output_dir(config, cfg)
    if make_plan:
        _mend_plan(
            cfg=cfg,
            config=config,
            out_dir=out_dir,
            renames=_parse_renames(rename or []),
            base=base,
            base_file=base_file,
            out=out or plan_path(out_dir),
            output_format=output_format,
            use_cache=use_cache,
            slack=slack,
        )
        return
    _mend_apply(
        cfg=cfg,
        path=plan_file if plan_file is not None else plan_path(out_dir),
        force=force,
        slack=slack,
    )


def _mend_plan(
    *,
    cfg: StitchConfig,
    config: Path,
    out_dir: Path,
    renames: dict[str, str],
    base: str | None,
    base_file: Path | None,
    out: Path,
    output_format: str,
    use_cache: bool,
    slack: bool,
) -> None:
    if output_format not in _MEND_FORMATS:
        _fail(f"unsupported --format '{output_format}' (expected: {', '.join(_MEND_FORMATS)})")
    graph_path = _graph_path(config)
    auto, notify_only = _mend_autonomy(cfg)
    # planning is the half of mend that waits -- on a multi-megabyte graph, on the Metabase
    # fetch, on one revision read per affected card -- so every step of it is named while
    # it runs. The rendered plan is printed after the display is torn down.
    with _live_progress() as progress:
        note = _progress_note(progress)

        read_task = progress.add_task("reading graphs", total=2)
        candidate = _read_graph_or_fail(graph_path)
        progress.update(read_task, completed=1)
        baseline = _impact_baseline(base, base_file, graph_path, note=note)
        progress.update(read_task, completed=2)

        if baseline.coverage.identifier_conflicts or candidate.coverage.identifier_conflicts:
            _fail("Mend cannot safely plan with Fabric identifier conflicts; resolve and rebuild")
        diff_task = progress.add_task("diffing against the baseline", total=1)
        diff, _report = impact_from_graphs(baseline, candidate)
        if set(diff.removed) & set(diff.added):
            _fail("Mend cannot safely repair a Fabric case-only rename; repair manually")
        progress.update(diff_task, completed=1)

        client = None if use_cache else _metabase_client(cfg, cache_dir=out_dir / "cache")
        fetch_task = progress.add_task(
            "reading the cached payload" if use_cache else "fetching Metabase", total=1
        )
        payload = _mend_payload(cfg, out_dir, client, note=note)
        progress.update(fetch_task, completed=1)

        # --use-cache never reaches the API, so there is no revision phase to show
        revisions: dict[int, int | None] = {}
        if client is not None:
            revisions_task = progress.add_task("reading card revisions", total=None)
            revisions = _card_revisions(
                client,
                baseline,
                diff,
                note=note,
                on_progress=lambda done, total: progress.update(
                    revisions_task, completed=done, total=total
                ),
            )

        plan_task = progress.add_task("planning repairs", total=1)
        plan = build_mend_plan(
            baseline,
            candidate,
            diff,
            payload,
            renames=renames,
            auto=auto,
            notify_only_collections=notify_only,
            revisions=revisions,
        )
        progress.update(plan_task, completed=1)

        write_task = progress.add_task("writing the plan", total=1)
        written = write_plan(plan, out)
        progress.update(write_task, completed=1)

    count = len(plan.cards)
    err_console.print(f"plan: {count} card{'' if count == 1 else 's'} -> {written}")
    typer.echo(format_plan(plan, output_format))
    if slack:
        _post_slack(cfg, format_plan(plan, "slack"), what="plan notice")


def _card_revisions(
    client: MetabaseClient | None,
    baseline: Graph,
    diff: ColumnDiff,
    *,
    note: Note = _stderr_note,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[int, int | None]:
    """Latest revision id per affected card -- the state a failed apply reverts to.

    Fetched only for the cards the diff actually reaches (a handful, not the estate), and
    only when mend already has a client: `--use-cache` plans without touching Metabase at
    all, and the apply loop then reads the revision id itself.

    The two are equivalent wherever a write actually happens, because the staleness guard
    refuses any card whose `updated_at` moved between plan and apply -- so the revision at
    plan time and the revision at apply time are the same revision. Capturing it here is the
    belt to the apply loop's braces, not a second opinion.
    """
    if client is None:
        return {}
    revisions: dict[int, int | None] = {}
    card_ids = list(affected_card_ids(baseline, diff))
    for done, card_id in enumerate(card_ids, start=1):
        try:
            revisions[card_id] = client.latest_card_revision(card_id)
        except MetabaseAPIError as exc:
            note(f"revisions: card {card_id} unreadable ({exc}) -- will use the plan")
            revisions[card_id] = None
        if on_progress is not None:
            on_progress(done, len(card_ids))
    return revisions


def _mend_apply(*, cfg: StitchConfig, path: Path, force: bool, slack: bool) -> None:
    try:
        plan = read_plan(path)
    except MendStoreError as exc:
        _fail(str(exc))
    if not plan.writing:
        err_console.print(f"apply: {path} has nothing to write")
    if force:
        err_console.print("apply: --force -- the staleness guard is off for this run")
    # each card is a re-read, a write and a re-execution against Metabase, so the count is
    # the only honest answer to "how far in is it" while the diffs scroll past
    with _live_progress() as progress:
        apply_task = progress.add_task("applying cards", total=len(plan.cards))
        outcome = apply_plan(
            plan,
            _metabase_client(cfg),
            auto=[MendAction(action) for action in cfg.mend.auto],
            notify_only_collections=cfg.mend.notify_only_collections,
            force=force,
            log=_paused_echo(progress),
            on_progress=lambda done, total: progress.update(
                apply_task, completed=done, total=total
            ),
        )
    typer.echo("")
    typer.echo(format_summary_text(outcome))
    if slack:
        _post_slack(cfg, format_summary_slack(outcome), what="summary")
    if outcome.failures:
        raise typer.Exit(code=1)


def _history_settings(config: Path) -> tuple[Path, int]:
    """(history directory, retention) -- usable without a stitch.yml, like _graph_path."""
    if config.is_file():
        cfg = _load_config_or_fail(config)
        return history_dir(_output_dir(config, cfg)), cfg.output.history_retention
    defaults = OutputConfig()
    return history_dir(Path(defaults.dir)), defaults.history_retention


def _history_row(entry: HistoryEntry, subject: str | None) -> str:
    row = f"  {entry.short_sha}  {entry.stored_at}  {entry.nodes} nodes / {entry.edges} edges"
    return f"{row}  {subject}" if subject else row


@app.command()
def history(
    json_output: Annotated[bool, typer.Option("--json", help="Emit the listing as JSON.")] = False,
    config: ConfigOpt = None,
) -> None:
    """List the graph baselines 'stitch build' stored locally, keyed by commit sha."""
    config = _resolve_config(config)
    directory, retention = _history_settings(config)
    entries = list(reversed(read_entries(directory)))
    subjects = {entry.sha: git.commit_subject(directory.parent, entry.sha) for entry in entries}

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "dir": directory.as_posix(),
                    "retention": retention,
                    "baselines": [
                        {
                            **entry.model_dump(mode="json"),
                            "short_sha": entry.short_sha,
                            "subject": subjects[entry.sha],
                        }
                        for entry in entries
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    if not entries:
        console.print(f"no graph baselines stored in {directory}")
        console.print(
            "  every 'stitch build' on a clean working tree stores one, keyed by the HEAD "
            "commit -- then 'stitch impact --base <ref>' needs nothing committed.",
            soft_wrap=True,
        )
        if retention <= 0:
            console.print("  history is off: set output.history_retention in stitch.yml")
        return

    plural = "" if len(entries) == 1 else "s"
    console.print(
        f"{len(entries)} baseline{plural} in {directory} (keeping {retention}), newest first"
    )
    # typer.echo, not console.print: commit subjects are user text and rich would read
    # a square-bracketed one as markup
    for entry in entries:
        typer.echo(_history_row(entry, subjects.get(entry.sha)))


def _score_tier(score: float) -> str:
    if score >= 5:
        return "exact"
    if score >= 4:
        return "prefix"
    if score >= 3:
        return "word"
    if score >= 2:
        return "substring"
    return "fuzzy"


@app.command()
def search(
    query: Annotated[
        str,
        typer.Argument(help="Free-text query over models, columns, fields, cards, dashboards."),
    ],
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit results as JSON lines for piping.")
    ] = False,
    limit: Annotated[int, typer.Option("--limit", help="Maximum results.")] = 20,
    config: ConfigOpt = None,
) -> None:
    """Search everything in graph.json from the terminal."""
    graph = _read_graph_or_fail(_graph_path(_resolve_config(config)))
    results = search_graph(graph, query, limit=limit)
    if json_output:
        for result in results:
            typer.echo(json.dumps(result.model_dump(mode="json"), sort_keys=True))
        return
    if not results:
        console.print("no results")
        return
    table = Table("type", "name", "context", "match")
    for result in results:
        table.add_row(
            result.node_type.value,
            result.name,
            result.context or "",
            _score_tier(result.score),
        )
    console.print(table)


@app.command()
def doctor(
    list_databases: Annotated[
        bool,
        typer.Option("--list-databases", help="List databases visible to the Metabase API key."),
    ] = False,
    write_access: Annotated[
        bool,
        typer.Option(
            "--write-access",
            help="Probe whether the API key could run 'stitch mend --apply'. Writes nothing.",
        ),
    ] = False,
    unbound: Annotated[
        bool, typer.Option("--unbound", help="List dbt models with no bound Metabase table.")
    ] = False,
    untraced: Annotated[
        bool, typer.Option("--untraced", help="List columns sqlglot could not trace.")
    ] = False,
    unresolved_cards: Annotated[
        bool,
        typer.Option(
            "--unresolved-cards", help="List unresolved cards with per-field-ref reasons."
        ),
    ] = False,
    powerbi: Annotated[
        bool, typer.Option("--powerbi", help="List unresolved Power BI metadata and bindings.")
    ] = False,
    dead: Annotated[
        bool,
        typer.Option(
            "--dead",
            help="Report dead weight: unconsumed columns, models feeding nothing, "
            "archived-but-bound cards.",
        ),
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit the --dead report as a JSON object.")
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Diagnose configuration, connectivity, and coverage gaps."""
    if json_output and not dead:
        _fail("--json is only supported with --dead")
    config = _resolve_config(config)
    cfg = _load_config_or_fail(config)
    graph_path = _output_dir(config, cfg) / "graph.json"

    if list_databases:
        try:
            databases = _metabase_client(cfg).list_databases()
        except MetabaseAPIError as exc:
            _fail(str(exc))
        for database in databases:
            console.print(str(database.get("name", "?")))
        return

    if write_access:
        _print_write_access(cfg)
        return

    if unbound or untraced or unresolved_cards or dead or powerbi:
        graph = _read_graph_or_fail(graph_path)
        if unbound:
            _print_list("unbound models", graph.coverage.unbound_models)
        if untraced:
            _print_untraced(graph)
        if unresolved_cards:
            _print_unresolved_cards(graph)
        if powerbi:
            _print_list("Power BI coverage gaps", graph.coverage.powerbi_unresolved)
        if dead:
            _print_dead(graph, json_output)
        return

    failed = False
    console.print(f"ok    {config} parses")

    target_path = _target_path(config, cfg)
    try:
        manifest = load_manifest(target_path)
        load_catalog(target_path)
        console.print(f"ok    dbt artifacts in {target_path} parse")
    except StitchArtifactError as exc:
        failed = True
        console.print(f"fail  {exc}")
    else:
        # parsing is not enough: column lineage is a sqlglot pass over compiled_code, so
        # a parse-only manifest leaves SPEC section 7.3 dark while everything here says ok (#97)
        compiled, uncompiled = compiled_model_counts(manifest)
        warning = _uncompiled_models_warning(compiled, uncompiled)
        if warning is None:
            if compiled:
                console.print(f"ok    all {compiled} dbt models carry compiled SQL")
        elif compiled:
            console.print(f"warn  {warning}", soft_wrap=True)
        else:
            # nothing at all to trace: the feature is off, not degraded
            failed = True
            console.print(f"fail  {warning}", soft_wrap=True)

    if graph_path.is_file():
        try:
            graph = read_graph(graph_path)
        except ValueError as exc:
            failed = True
            console.print(f"fail  {graph_path} does not parse: {exc}")
        else:
            expected = Graph.model_fields["schema_version"].default
            if graph.schema_version != expected:
                failed = True
                console.print(
                    f"fail  {graph_path} has schema_version {graph.schema_version}, "
                    f"expected {expected} -- rebuild with this stitch version"
                )
            else:
                console.print(
                    f"ok    {graph_path}: schema_version {graph.schema_version}, "
                    f"{len(graph.nodes)} nodes / {len(graph.edges)} edges"
                )
    else:
        failed = True
        console.print(f"fail  graph.json not found at {graph_path} -- run 'stitch build'")

    if cfg.metabase:
        credentials.restore_api_key(cfg)
        if cfg.metabase.missing_env:
            names = ", ".join(dict.fromkeys(cfg.metabase.missing_env))
            console.print(f"skip  Metabase: {names} not set -- skipping connectivity check")
        else:
            try:
                version = _metabase_client(cfg).assert_version()
                console.print(f"ok    Metabase reachable, version {version}")
            except MetabaseAPIError as exc:
                failed = True
                console.print(f"fail  Metabase: {exc}")
    if cfg.powerbi:
        if cfg.powerbi.missing_env:
            console.print("skip  Power BI: " + ", ".join(cfg.powerbi.missing_env) + " not set")
        else:
            try:
                if cfg.powerbi.scan_file:
                    load_scan(config.parent / cfg.powerbi.scan_file)
                    console.print("ok    Power BI scan file parses")
                else:
                    PowerBIClient(cfg.powerbi).fetch_all()
                    console.print("ok    Power BI workspace scan succeeded")
            except PowerBIAPIError as exc:
                failed = True
                console.print(f"fail  Power BI: {exc}")

    if failed:
        raise typer.Exit(code=1)


def _print_list(label: str, items: list[str]) -> None:
    console.print(f"{label} ({len(items)}):")
    for item in items:
        console.print(f"  {item}", soft_wrap=True)


def _print_untraced(graph: Graph) -> None:
    """The untraced columns, each with WHY, biggest cluster first (#147).

    The bare list was a dead end: 742 ids say nothing about what to do next. Sorted
    by cluster size because these gaps share causes -- one undocumented upstream
    takes its whole downstream subtree with it, so the top row is usually one fix.
    """
    if graph.coverage.identifier_conflicts:
        _print_list("Fabric identifier conflicts", graph.coverage.identifier_conflicts)
    untraced = graph.coverage.untraced_columns
    console.print(f"untraced columns ({len(untraced)}):")
    if not untraced:
        return

    reasons = {
        node.node_id: str(node.properties.get("trace_reason") or "")
        for node in graph.nodes
        if node.node_type == NodeType.COLUMN
    }
    # a graph built before #147 carries no reasons at all -- say so once rather than
    # printing an empty column next to every row
    grouped: dict[str, list[str]] = {}
    for node_id in untraced:
        grouped.setdefault(reasons.get(node_id, ""), []).append(node_id)
    if set(grouped) == {""}:
        console.print("  (this graph predates per-column reasons -- rebuild to get them)")
        for node_id in untraced:
            console.print(f"  {node_id}", soft_wrap=True)
        return

    clusters = sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0]))

    # with one cluster the summary would only repeat the header count
    if len(clusters) > 1:
        summary = Table(title=None, show_edge=False, pad_edge=False)
        summary.add_column("why")
        summary.add_column("columns", justify="right")
        for reason, ids in clusters:
            summary.add_row(_trace_reason_label(reason), str(len(ids)))
        console.print(summary)

    detail = Table(title=None, show_edge=False, pad_edge=False)
    detail.add_column("column", overflow="fold")
    detail.add_column("why")
    for reason, ids in clusters:
        label = _trace_reason_label(reason)
        for node_id in sorted(ids):
            detail.add_row(node_id, label)
    console.print(detail)


def _trace_reason_label(reason: str) -> str:
    return TRACE_REASON_LABELS.get(reason) or (reason or "reason not recorded")


def _print_write_access(cfg: StitchConfig) -> None:
    """`doctor --write-access`: could `stitch mend --apply` do its job with this key?

    Read-only by construction. Metabase has no dry-run write, so the probe reads the three
    things an apply depends on -- who the key is, which cards report `can_write`, and whether
    revision history is readable (the revert target) -- and then echoes the autonomy dial, so
    "mend would write nothing here" is visible before anyone wonders why nothing happened.
    """
    client = _metabase_client(cfg)
    failed = False
    try:
        user = client.current_user()
    except MetabaseAPIError as exc:
        _fail(f"Metabase: {exc}")
    who = user.get("common_name") or user.get("email") or user.get("id") or "?"
    admin = " (admin)" if user.get("is_superuser") else ""
    console.print(f"ok    API key authenticates as {who}{admin}")

    try:
        cards = [card for card in client.list_cards() if isinstance(card, dict)]
    except MetabaseAPIError as exc:
        _fail(f"Metabase: could not list cards: {exc}")
    writable = [card for card in cards if card.get("can_write") is True]
    refused = [card for card in cards if card.get("can_write") is False]
    unknown = len(cards) - len(writable) - len(refused)
    if writable:
        console.print(f"ok    {len(writable)}/{len(cards)} cards report can_write")
    if refused:
        console.print(
            f"warn  {len(refused)} card(s) are read-only for this key "
            "-- mend records those as skipped rather than failing the run"
        )
    if unknown:
        console.print(
            f"skip  {unknown} card(s) do not report can_write -- this Metabase version does "
            "not say, so mend finds out per card at apply time"
        )
    if not writable and not unknown:
        failed = True
        console.print("fail  no card is writable with this key -- mend --apply would write nothing")

    probe = next(
        (card["id"] for card in [*writable, *cards] if isinstance(card.get("id"), int)), None
    )
    if probe is None:
        console.print("skip  no card to probe revision history with")
    elif client.card_revisions(probe):
        console.print(
            "ok    revision history readable -- failed query validation attempts rollback "
            "through it"
        )
    else:
        console.print(
            "warn  revision history not readable -- failed query validation attempts to restore "
            "the query captured in the plan instead; rollback can fail"
        )

    auto = ", ".join(cfg.mend.auto) or "<empty: every action downgrades to notify>"
    notify_only = ", ".join(cfg.mend.notify_only_collections) or "<none>"
    console.print(f"info  mend.auto: {auto}")
    console.print(f"info  mend.notify_only_collections: {notify_only}")
    if not cfg.mend.slack_webhook:
        console.print(
            "info  mend.slack_webhook not set -- the notice and summary print locally only"
        )
    elif cfg.mend.missing_env:
        failed = True
        names = ", ".join(dict.fromkeys(cfg.mend.missing_env))
        console.print(f"fail  mend.slack_webhook references {names}, which is not set")
    else:
        console.print("ok    mend.slack_webhook configured")

    if failed:
        raise typer.Exit(code=1)


def _print_dead(graph: Graph, json_output: bool) -> None:
    """typer.echo, not console.print: card titles are Metabase user input, and rich
    would swallow a square-bracketed one as markup."""
    report = dead_report(graph)
    if json_output:
        typer.echo(json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True))
        return
    typer.echo(format_dead_report(report))


def _print_unresolved_cards(graph: Graph) -> None:
    console.print(f"unresolved cards ({len(graph.coverage.unresolved_cards)}):")
    refs_by_card: dict[Any, list[dict[str, Any]]] = {}
    for problem in graph.coverage.unresolved_field_refs:
        refs_by_card.setdefault(problem.get("card_id"), []).append(problem)
    for card_id in graph.coverage.unresolved_cards:
        problems = refs_by_card.get(card_id)
        if not problems:
            console.print(f"  card {card_id}: no resolvable query", soft_wrap=True)
            continue
        for problem in problems:
            ref = problem.get("ref")
            suffix = f" -- ref {ref}" if ref is not None else ""
            console.print(f"  card {card_id}: {problem.get('reason')}{suffix}", soft_wrap=True)


def _default_out_dir(config: Path, name: str) -> Path:
    if config.is_file():
        return _output_dir(config, _load_config_or_fail(config)) / name
    return Path(".stitch") / name


@app.command()
def export(
    output_format: Annotated[
        str, typer.Option("--format", help="Export format: jsonl or site.")
    ] = "jsonl",
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output directory (default: <output.dir>/export or /site)."),
    ] = None,
    config: ConfigOpt = None,
) -> None:
    """Export graph.json as flat agent-friendly records, or as a static site."""
    if output_format not in ("jsonl", "site"):
        _fail(f"unsupported --format '{output_format}' (expected: jsonl, site)")
    config = _resolve_config(config)
    graph_path = _graph_path_or_fail(_graph_path(config))

    if output_format == "site":
        out = out or _default_out_dir(config, "site")
        try:
            site_dir = export_site(
                graph_path,
                out,
                _metabase_url(config),
                strip_model_prefixes=_strip_model_prefixes(config),
                table_prefixes=_table_prefixes(config),
            )
        except (StitchAppError, ValueError) as exc:
            _fail(str(exc))
        console.print(
            f"wrote {site_dir / 'index.html'} -- open it or host the directory", soft_wrap=True
        )
        return

    out = out or _default_out_dir(config, "export")
    nodes_path, edges_path = export_jsonl(read_graph(graph_path), out)
    console.print(f"wrote {nodes_path} and {edges_path}")


def _print_diff(diff: str) -> None:
    """Colourize a unified diff without letting rich interpret its contents as markup."""
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            style = "bold"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        elif line.startswith("@@"):
            style = "cyan"
        else:
            style = ""
        console.print(line, style=style, highlight=False, soft_wrap=True, markup=False)


def _git_dirty(path: Path) -> bool:
    """Whether `path` has uncommitted changes (untracked counts). Not a repo -> nothing to guard."""
    result = subprocess.run(
        ["git", "status", "--porcelain", "--", path.name],
        cwd=path.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return False
    return bool(result.stdout.strip())


_GRAPH_PATCHED = (
    "graph updated, refresh the app · next 'stitch build' will confirm them from the manifest"
)


def _applied_label(plan: apply_service.ApplyPlan, outcome: apply_service.ApplyOutcome) -> str:
    """ "2 relationships and 1 description" -- what the closing line counts."""
    counts = (
        (sum(1 for e in plan.changes.relationships if e.id in outcome.applied_ids), "relationship"),
        (sum(1 for e in plan.changes.descriptions if e.id in outcome.applied_ids), "description"),
    )
    parts = [f"{count} {noun}{'s' if count != 1 else ''}" for count, noun in counts if count]
    return " and ".join(parts) or "nothing"


def _report_graph_patch(patch: apply_service.GraphPatch | None, applied: str | None) -> None:
    """Print the graph-patch notes, then the closing line (`applied` prefixes it when given)."""
    if patch is not None and patch.note:
        console.print(f"note: {patch.note}", soft_wrap=True)
    if patch is not None and patch.skipped:
        count = len(patch.skipped)
        console.print(
            f"note: {count} applied change{'s' if count != 1 else ''} not added to the graph -- "
            f"{'their' if count != 1 else 'its'} models or columns are not in it yet; the next "
            "'stitch build' picks them up",
            soft_wrap=True,
        )
        for label in patch.skipped:
            console.print(f"    {label}", soft_wrap=True)
    patched = patch is not None and patch.patched
    if applied is None:
        if patched:
            console.print(_GRAPH_PATCHED, soft_wrap=True)
        return
    console.print(f"{applied} — {_GRAPH_PATCHED}" if patched else applied, soft_wrap=True)


def _warn_dropped_cardinality(plan: apply_service.ApplyPlan) -> None:
    """A relationships test cannot carry cardinality -- say so before writing one."""
    if plan.write_to != "relationships_test":
        return
    dropped = {
        result.entry.cardinality
        for result in plan.planned
        if isinstance(result.entry, StagedRelationship)
        and result.entry.cardinality != "many-to-one"
    }
    if dropped:
        console.print(
            f"[yellow]warning:[/] a relationships test cannot carry cardinality "
            f"({', '.join(sorted(dropped))}) -- set relationships.write_to: meta to keep it",
            soft_wrap=True,
        )


def _report_plan(plan: WritePlan, root: Path) -> None:
    for result in plan.unchanged:
        console.print(f"skip  {result.entry.label} -- {result.message}", soft_wrap=True)
    for result in plan.failures:
        console.print(
            f"[red]cannot apply[/red] {result.entry.label}\n  {result.message}", soft_wrap=True
        )
    diff = plan.diff(root)
    if diff:
        console.print()
        _print_diff(diff)
        console.print()


@app.command()
def apply(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show the diff and stop without writing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Write even when a target schema file has uncommitted edits."),
    ] = False,
    no_graph_update: Annotated[
        bool,
        typer.Option("--no-graph-update", help="Do not patch the applied edges into graph.json."),
    ] = False,
    build_after: Annotated[
        bool,
        typer.Option(
            "--build",
            help="Run a full 'stitch build' afterwards (ignored with --dry-run).",
        ),
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Materialize staged relationships and description edits into model YAML.

    Reads .stitch/staged_relationships.yml and .stitch/staged_descriptions.yml -- everything
    staged in `stitch serve` -- and writes each change into the owning model's schema file:
    relationships onto the FK column in the form chosen by relationships.write_to,
    descriptions onto the model or column entry. One diff preview, one confirmation, one pass.
    Applied entries clear from their store; entries that could not be applied stay staged and
    are reported.

    What was applied is then patched into .stitch/graph.json -- `relates_to` edges and node
    descriptions -- so the app shows the change on a refresh instead of after the next build
    (--no-graph-update opts out). --build reconciles the whole graph from the manifest
    instead, docs generate and all.

    Exit codes: 0 applied or nothing to do, 1 on any refusal or error.
    """
    config = _resolve_config(config)
    cfg = _load_config_or_fail(config)
    try:
        plan = apply_service.build_plan(config, cfg)
    except StagedStoreError as exc:
        _fail(str(exc))
    except StitchArtifactError as exc:
        _fail(str(exc))
    except NotImplementedError as exc:
        _fail(str(exc))

    staged = plan.paths.relationships_store
    if not len(plan.changes):
        console.print(
            f"nothing staged in {staged.parent} -- draw relationships or edit a description "
            "in 'stitch serve' first",
            soft_wrap=True,
        )
        return

    relationships = len(plan.changes.relationships)
    descriptions = len(plan.changes.descriptions)
    if relationships:
        console.print(
            f"{relationships} staged relationship{'s' if relationships != 1 else ''} "
            f"-> {plan.write_to}",
            soft_wrap=True,
        )
    if descriptions:
        console.print(
            f"{descriptions} staged description{'s' if descriptions != 1 else ''}", soft_wrap=True
        )
    root = plan.paths.project_dir.resolve()
    _report_plan(plan.plan, root)
    _warn_dropped_cardinality(plan)

    if dry_run:
        console.print(
            f"--dry-run: nothing written ({len(plan.edits)} file"
            f"{'s' if len(plan.edits) != 1 else ''} would change)",
            soft_wrap=True,
        )
        if plan.failures:
            raise typer.Exit(code=1)
        return

    refused = apply_service.refusals(plan, force=force)
    for edit in refused:
        console.print(
            f"[red]refusing[/red] {edit.path} has uncommitted changes -- "
            "commit or stash it, or re-run with --force",
            soft_wrap=True,
        )
    writable = [edit for edit in plan.edits if edit not in refused]
    if refused and not writable:
        raise typer.Exit(code=1)
    if (
        writable
        and not yes
        and not typer.confirm(f"apply to {len(writable)} file(s)?", default=False)
    ):
        console.print("aborted -- nothing written")
        raise typer.Exit(code=1)

    try:
        outcome = apply_service.execute(plan, refused, update_graph=not no_graph_update)
    except apply_service.YamlWriteConflict as exc:
        _fail(str(exc))
    for path in outcome.written:
        console.print(f"wrote {path}", soft_wrap=True)

    if not outcome.applied:
        console.print("nothing to write")
    elif not outcome.written:
        # everything appliable was already in the repo: the entries still clear, and the graph
        # patch is what keeps the change visible once the staged edge leaves the app
        console.print(
            f"cleared {len(outcome.cleared)} already-declared entr"
            f"{'ies' if len(outcome.cleared) != 1 else 'y'} from {staged.parent}",
            soft_wrap=True,
        )
        _report_graph_patch(outcome.graph, None)
    else:
        _report_graph_patch(outcome.graph, f"applied {_applied_label(plan, outcome)}")
    if outcome.still_staged:
        console.print(
            f"{outcome.still_staged} change{'s' if outcome.still_staged != 1 else ''} still staged",
            soft_wrap=True,
        )

    if build_after:
        console.print()
        _run_build(config=config)
    if plan.failures or refused:
        raise typer.Exit(code=1)


@app.command(name="migrate-relationships")
def migrate_relationships(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show the diff and stop without writing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Write even when a target schema file has uncommitted edits."),
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Rewrite `metabase.fk_*` relationship declarations in the configured write form.

    For repos that declared relationships before the written form defaulted to a dbt
    `relationships` test: each declaration is restated as a test and the two meta keys
    it replaces are removed, so the FK fact lives in one place instead of two. The
    cardinality key stays -- a test has no field for arity, so it is the only thing
    remembering whether the join is many-to-one or one-to-one.

    Nothing is redrawn and nothing is inferred: only declarations already in the repo
    are rewritten. Composite and conceptual `stitch.relationships` entries are left
    alone, having no test form to migrate into.

    Same ceremony as `stitch apply`: one diff preview, one confirmation, files with
    uncommitted changes refused, and any schema file stitch cannot reproduce
    byte-for-byte reported rather than reformatted.

    Exit codes: 0 migrated or nothing to do, 1 on any refusal or error.
    """
    config = _resolve_config(config)
    cfg = _load_config_or_fail(config)
    if cfg.relationships.write_to == "meta":
        console.print(
            "relationships.write_to is already 'meta' -- there is nothing to migrate to. "
            "Set it to 'relationships_test' first.",
            soft_wrap=True,
        )
        return
    try:
        plan = apply_service.migration_plan(config, cfg)
    except StitchArtifactError as exc:
        _fail(str(exc))
    except NotImplementedError as exc:
        _fail(str(exc))

    if not plan.plan.results:
        console.print(
            "no meta-form relationship declarations found -- nothing to migrate",
            soft_wrap=True,
        )
        return

    planned = len(plan.plan.planned)
    console.print(
        f"{planned} meta declaration{'s' if planned != 1 else ''} -> {plan.write_to}",
        soft_wrap=True,
    )
    root = plan.paths.project_dir.resolve()
    _report_plan(plan.plan, root)

    if dry_run:
        console.print(
            f"--dry-run: nothing written ({len(plan.edits)} file"
            f"{'s' if len(plan.edits) != 1 else ''} would change)",
            soft_wrap=True,
        )
        if plan.plan.failures:
            raise typer.Exit(code=1)
        return

    refused = apply_service.refusals(plan, force=force)
    for edit in refused:
        console.print(
            f"[red]refusing[/red] {edit.path} has uncommitted changes -- "
            "commit or stash it, or re-run with --force",
            soft_wrap=True,
        )
    writable = [edit for edit in plan.edits if edit not in refused]
    if refused and not writable:
        raise typer.Exit(code=1)
    if not writable:
        console.print("nothing to write -- every declaration is already in the target form")
        return
    if not yes and not typer.confirm(f"migrate {len(writable)} file(s)?", default=False):
        console.print("aborted -- nothing written")
        raise typer.Exit(code=1)

    # No store to clear and no graph patch: the relationships already existed, this
    # only changes the form they are written in. The next build re-reads them, now
    # from the tests, and they come back validated instead of declared.
    try:
        written = apply_service.apply_plan(writable)
    except apply_service.YamlWriteConflict as exc:
        _fail(str(exc))
    for path in written:
        console.print(f"wrote {path}", soft_wrap=True)
    console.print("run 'stitch build' to pick the rewritten declarations back up", soft_wrap=True)
    if plan.plan.failures or refused:
        raise typer.Exit(code=1)


@app.command()
def init(
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite an existing stitch.yml without asking.")
    ] = False,
    configure_only: Annotated[
        bool,
        typer.Option(
            "--configure-only", help="Configure the connection without building or serving."
        ),
    ] = False,
    no_serve: Annotated[
        bool,
        typer.Option("--no-serve", help="Complete setup and build, then exit without serving."),
    ] = False,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the app after setup and build.")
    ] = True,
    port: Annotated[int, typer.Option("--port", min=1, max=65535, help="Local app port.")] = 8787,
) -> None:
    """Connect your dbt project to Metabase, build lineage, and open Stitch.

    Existing settings and OS-stored credentials are reused on retry. Environment keys
    take precedence for CI. Secrets never go into project files.
    """
    try:
        result = run_init(
            start_dir=Path.cwd(),
            prompter=ConsolePrompter(console),
            force=force,
            configure_only=configure_only,
        )
    except StitchInitError as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"could not prepare project files: {exc} -- re-run 'stitch init' to continue")
    if not result.healthy:
        raise typer.Exit(code=1)
    if configure_only:
        console.print("Configured. Run 'stitch init' to build and open Stitch.")
        return
    with credentials.credential_environment(result.credentials):
        console.print("Building your column lineage...")
        try:
            # init has already checked/generated artifacts; do not run dbt twice.
            _run_build(config=result.config_path, docs=False)
        except typer.Exit:
            console.print("Setup is saved. Re-run 'stitch init' to retry the build.")
            raise
        graph = _read_graph_or_fail(_graph_path(result.config_path))
        column = first_impact_column(graph)
        console.print("Baseline saved. Future builds compare changes against this graph.")
        if column:
            radius = column_blast_radius(graph, column)
            console.print(
                f"Start with {radius.label} to inspect its downstream reports.",
                soft_wrap=True,
            )
        else:
            console.print("Search your models and columns. Review coverage gaps in the app.")
        if no_serve:
            console.print("Ready. Run 'stitch serve' to open the app.")
            return
        console.print("Starting Stitch. Press Ctrl+C when you are done.")
        _run_serve(
            config=result.config_path, port=port, open_browser=open_browser, initial_node=column
        )


def _open_browser_soon(url: str) -> None:
    """uvicorn.run blocks, so the browser opens from a timer thread once it is listening."""
    threading.Timer(0.5, webbrowser.open, [url]).start()


@app.command()
def serve(
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8787,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the app in a browser at startup.")
    ] = True,
    config: ConfigOpt = None,
) -> None:
    """Run the local lineage and impact app."""
    _run_serve(config=config, port=port, host=host, open_browser=open_browser)


def _run_serve(
    *,
    config: Path | None = None,
    port: int = 8787,
    host: str = "127.0.0.1",
    open_browser: bool = True,
    initial_node: str | None = None,
) -> None:
    # deferred: importing FastAPI/uvicorn costs every other command a few hundred ms
    import uvicorn

    from stitch_lineage.app.server import create_app
    from stitch_lineage.mend_runtime import MendRuntime

    config = _resolve_config(config)
    graph_path = _graph_path_or_fail(_graph_path(config))
    staged = _default_out_dir(config, STAGED_FILENAME)
    descriptions = _default_out_dir(config, DESCRIPTIONS_FILENAME)
    # apply from the app needs the config it would apply with; without a stitch.yml the app
    # still serves the graph, it just cannot write the repo
    context = (
        apply_service.ApplyContext(config=config, cfg=_load_config_or_fail(config))
        if config.is_file()
        else None
    )
    try:
        server = create_app(
            graph_path,
            _metabase_url(config),
            staged_path=staged,
            descriptions_path=descriptions,
            apply_context=context,
            mend=MendRuntime(config, graph_path) if context and context.cfg.metabase else None,
            strip_model_prefixes=_strip_model_prefixes(config),
            table_prefixes=_table_prefixes(config),
            bind_host=host,
        )
    except StitchAppError as exc:
        _fail(str(exc))
    url = f"http://{host}:{port}"
    console.print(f"stitch serve -> {url}   (graph: {graph_path})", soft_wrap=True)
    if open_browser:
        destination = f"{url}/#/node/{quote(initial_node, safe='')}" if initial_node else url
        _open_browser_soon(destination)
    uvicorn.run(server, host=host, port=port, log_level="warning")
