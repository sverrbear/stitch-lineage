"""stitch.yml -> validated StitchConfig (SPEC.md section 6.1)."""

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)
from ruamel.yaml import YAML

from stitch_lineage.payloads import PowerBIDatabaseMapping, PowerBITableMapping

_ENV_REF = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}")


class StitchConfigError(Exception):
    """Unusable stitch.yml: parse failure, missing values, missing env vars, literal secrets."""


class DbtConfig(BaseModel):
    project_dir: str = "."
    target_path: str = "target/"
    # run `dbt docs generate` automatically at the start of every `stitch build`
    # (overridable per invocation with --docs/--no-docs)
    auto_docs: bool = False
    # extra args appended to the dbt docs generate command, e.g. ["--target", "prod"]
    docs_args: list[str] = Field(default_factory=list)


class MetabaseDatabaseMapping(BaseModel):
    metabase_name: str
    dbt_database: str
    # prefix present on dbt physical table names but absent in the BI database --
    # stripped (case-insensitively, anchored at the start) before matching, so
    # dev-target artifacts (sis_fct_matches) bind to a prod-pointed Metabase
    # (fct_matches). Env-interpolable, e.g. table_prefix: ${USER_PREFIX}_
    table_prefix: str = ""


class MetabaseConfig(BaseModel):
    url: str
    api_key: str = Field(repr=False)
    _api_key_env: str | None = PrivateAttr(default=None)
    min_version: str = "0.49"
    databases: list[MetabaseDatabaseMapping]
    include_schemas: list[str] = Field(default_factory=list)
    exclude_collections: list[str] = Field(default_factory=list)
    # dbt packages whose models are not expected in Metabase (elementary,
    # dbt_artifacts, ...). They keep their lineage; they leave the bind
    # denominator, so "unbound" means "we expected this and did not find it".
    exclude_packages: list[str] = Field(default_factory=list)
    # same, per model: fnmatch globs on the dbt model name, e.g. ["stg_*"]
    exclude_models: list[str] = Field(default_factory=list)
    missing_env: list[str] = Field(default_factory=list, exclude=True, repr=False)

    def require_env(self) -> None:
        """Raise unless every ${ENV_VAR} in the metabase section resolved at load time.

        Commands that call the Metabase API must call this up front, before doing any
        work; commands that never touch the API (build --no-metabase, impact, search,
        export, doctor --unbound/--untraced) work without the env vars set.

        The message is only the headline -- the CLI appends the why and the fix.
        """
        names = list(dict.fromkeys(self.missing_env))
        if names:
            plural = len(names) > 1
            raise StitchConfigError(
                f"environment variable{'s' if plural else ''} {', '.join(names)} "
                f"{'are' if plural else 'is'} referenced in stitch.yml but not set"
            )


class PowerBIConfig(BaseModel):
    scan_file: str | None = None
    tenant_id: str | None = None
    client_id: str | None = None
    client_secret: str | None = Field(default=None, repr=False)
    workspace_ids: list[str] = Field(default_factory=list)
    databases: list[PowerBIDatabaseMapping] = Field(default_factory=list)
    tables: list[PowerBITableMapping] = Field(default_factory=list)
    missing_env: list[str] = Field(default_factory=list, exclude=True, repr=False)
    missing_mapping_env: list[str] = Field(default_factory=list, exclude=True, repr=False)

    @model_validator(mode="after")
    def validate_source(self) -> "PowerBIConfig":
        if self.scan_file:
            if self.tenant_id or self.client_id or self.client_secret or self.workspace_ids:
                raise ValueError("powerbi.scan_file cannot be combined with live scan settings")
        elif not all((self.tenant_id, self.client_id, self.client_secret, self.workspace_ids)):
            raise ValueError(
                "powerbi requires scan_file or tenant_id, client_id, "
                "client_secret and workspace_ids"
            )
        keys = [(m.dataset_id.casefold(), m.table.casefold()) for m in self.tables]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate powerbi.tables mapping")
        return self

    def require_env(self) -> None:
        if self.missing_env:
            raise StitchConfigError(
                "Power BI environment variables not set: "
                + ", ".join(dict.fromkeys(self.missing_env))
            )

    def require_mapping_env(self) -> None:
        """Binding requires resolved mappings even when the scan is reused offline."""
        if self.missing_mapping_env:
            raise StitchConfigError(
                "Power BI mapping environment variables not set: "
                + ", ".join(dict.fromkeys(self.missing_mapping_env))
            )


class MendConfig(BaseModel):
    """`stitch mend` autonomy and its Slack destination (SPEC.md section 14).

    `auto` is the real safety dial: an action named here is applied without a human gate,
    and an action removed from it downgrades to `notify` -- the card is listed in the notice
    and written to by nobody. Only `repoint` is on by default: it follows an explicitly
    declared rename. `strip` and `archive` require opt-in. A card with a dead filter removed
    can run and show different numbers under the same title, which re-execution validation
    cannot catch. An explicit empty list disables every write.

    `notify_only_collections` are glob patterns matched against collection names and full
    paths (personal collections match "*Personal*" whatever they are called). Cards there
    are never written to.
    """

    slack_webhook: str | None = None
    auto: list[str] = Field(default_factory=lambda: ["repoint"])
    notify_only_collections: list[str] = Field(default_factory=lambda: ["*Personal*"])
    missing_env: list[str] = Field(default_factory=list, exclude=True, repr=False)

    @field_validator("auto")
    @classmethod
    def _validate_auto(cls, value: list[str]) -> list[str]:
        allowed = ("repoint", "strip", "archive")
        for action in value:
            if action == "notify":
                raise ValueError(
                    "mend.auto must not list 'notify' -- notify is the absence of a write, "
                    "not an autonomy level. Remove an action to downgrade it to notify."
                )
            if action not in allowed:
                raise ValueError(
                    f"mend.auto: unknown action '{action}' (expected any of {', '.join(allowed)})"
                )
        return list(dict.fromkeys(value))

    def require_env(self) -> None:
        """Raise unless every ${ENV_VAR} in the mend section resolved at load time.

        Same lazy contract as MetabaseConfig: a webhook variable that is only set in CI must
        not stop `stitch serve` from starting on a laptop, so the failure lands when a
        command actually wants to post.
        """
        names = list(dict.fromkeys(self.missing_env))
        if names:
            plural = len(names) > 1
            raise StitchConfigError(
                f"environment variable{'s' if plural else ''} {', '.join(names)} "
                f"{'are' if plural else 'is'} referenced in the mend section of stitch.yml "
                "but not set"
            )


class RelationshipsConfig(BaseModel):
    # A drawn relationship is written as a dbt `relationships` test by default (#134):
    # dbt-native and tool-agnostic -- dbt-metabase infers FKs from these tests and
    # dbterd reads them -- where the `metabase.fk_*` meta keys only one tool understands.
    # `meta` and `contract_constraint` stay available for repos that want them.
    write_to: Literal["meta", "relationships_test", "contract_constraint"] = "relationships_test"
    # exactly [target_table_key, target_field_key]; consumed by resolve_dbt
    fk_meta_keys: list[str] = Field(
        default_factory=lambda: ["metabase.fk_target_table", "metabase.fk_target_field"],
        min_length=2,
        max_length=2,
    )
    cardinality_meta_key: str = "relationship_type"
    validated_test_severity: str = "warn"
    # Where `to`/`field` sit under `relationships:`. dbt 1.10 moved test arguments into
    # an `arguments:` mapping and a repo on an older dbt cannot read that spelling, so
    # "auto" reuses whichever form the column -- then the file -- already uses and falls
    # back to flat, exactly how the `data_tests`/`tests` key is decided.
    test_argument_style: Literal["auto", "flat", "arguments"] = "auto"


class WriteConfig(BaseModel):
    """Which model owns a declaration, when it was drawn on a view of another model."""

    # Presentation-layer prefixes, e.g. ["viz_"]. A relationship or description staged
    # against `viz_dim_users` is WRITTEN onto `dim_users`, when a model by that name is
    # in the manifest. Metabase sees the view, so that is the only name stitch can bind
    # to; the model underneath is the one a repo maintains -- and where the viz layer's
    # YAML is generated, a write to the view is regenerated away the same day.
    # Distinct from serve.strip_model_prefixes, which only hides the prefix on screen.
    strip_model_prefixes: list[str] = Field(default_factory=list)


class OutputConfig(BaseModel):
    dir: str = ".stitch/"
    retain_cache_runs: int = 3
    # how many SHA-keyed graph snapshots `.stitch/history/` keeps for `impact --base`
    # (issue #87). 0 turns history off and clears whatever is already stored.
    history_retention: int = Field(default=20, ge=0)


class ServeConfig(BaseModel):
    """App presentation defaults, shared by `stitch serve` and `export --format site`."""

    # Legacy erd_default_scope keys are ignored, like other unknown presentation keys.
    # Routing prefixes the app strips from a model's DISPLAY name, e.g.
    # ["viz_", "sv_"] so `viz_dim_users` reads as `dim_users`. Purely cosmetic:
    # ids, search keys and everything written back keep the real dbt name.
    strip_model_prefixes: list[str] = Field(default_factory=list)


class StitchConfig(BaseModel):
    _config_path: Path | None = PrivateAttr(default=None)
    dbt: DbtConfig = Field(default_factory=DbtConfig)
    metabase: MetabaseConfig | None = None
    powerbi: PowerBIConfig | None = None
    relationships: RelationshipsConfig = Field(default_factory=RelationshipsConfig)
    write: WriteConfig = Field(default_factory=WriteConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    serve: ServeConfig = Field(default_factory=ServeConfig)
    mend: MendConfig = Field(default_factory=MendConfig)


def load_config(path: Path, *, env: Mapping[str, str] | None = None) -> StitchConfig:
    """Parse and validate stitch.yml, interpolating ${ENV_VAR} references.

    Hard rule: metabase.api_key, powerbi.client_secret and mend.slack_webhook must be
    whole-value env references
    in the file -- a literal secret in stitch.yml is a startup error, not a warning.

    Env interpolation of the metabase, powerbi and mend sections is lazy/tolerant: a
    referenced-but-unset env var is not a load error; the raw reference is kept, the name
    recorded on cfg.<section>.missing_env, and require_env() raises when a command that
    actually needs the values runs. Power BI records missing mapping variables separately
    because an offline build rebinds using these mappings without needing scan credentials
    or a scan file. A laptop without the variables must still be able to run `stitch serve`.
    All other sections interpolate strictly.
    """
    if not path.is_file():
        raise StitchConfigError(f"config file not found: {path} -- run 'stitch init' to create one")
    yaml = YAML(typ="safe")
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise StitchConfigError(f"could not parse {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise StitchConfigError(f"{path} must contain a YAML mapping")

    metabase = raw.get("metabase")
    powerbi = raw.get("powerbi")
    if metabase is None and powerbi is None:
        raise StitchConfigError("configure at least one of metabase or powerbi")
    api_key = None
    if metabase is not None:
        if not isinstance(metabase, dict):
            raise StitchConfigError("metabase section is required -- see SPEC.md section 6.1")
        api_key = metabase.get("api_key")
        if api_key is None:
            raise StitchConfigError(
                "metabase.api_key is required -- set it to an environment variable reference "
                "like ${STITCH_METABASE_API_KEY}"
            )
        if not isinstance(api_key, str) or _ENV_REF.fullmatch(api_key) is None:
            raise StitchConfigError(
                "metabase.api_key must be an environment variable reference like "
                "${STITCH_METABASE_API_KEY} -- a literal key in stitch.yml is an error"
            )
        if not metabase.get("url"):
            raise StitchConfigError("metabase.url is required")
        if not metabase.get("databases"):
            raise StitchConfigError(
                "metabase.databases is required -- run 'stitch doctor --list-databases'"
            )

    if isinstance(powerbi, dict):
        secret = powerbi.get("client_secret")
        if secret is not None and (
            not isinstance(secret, str) or _ENV_REF.fullmatch(secret) is None
        ):
            raise StitchConfigError(
                "powerbi.client_secret must be an environment variable reference"
            )

    mend = raw.get("mend")
    if isinstance(mend, dict):
        webhook = mend.get("slack_webhook")
        if webhook is not None and (
            not isinstance(webhook, str) or _ENV_REF.fullmatch(webhook) is None
        ):
            raise StitchConfigError(
                "mend.slack_webhook must be an environment variable reference like "
                "${STITCH_SLACK_WEBHOOK_URL} -- a literal webhook URL in stitch.yml is an "
                "error, for the same reason a literal API key is: it grants posting rights "
                "to anyone who reads the repo"
            )

    missing: list[str] = []
    mend_missing: list[str] = []
    powerbi_missing: list[str] = []
    powerbi_mapping_missing: list[str] = []
    lazy = {"metabase": missing, "mend": mend_missing, "powerbi": powerbi_missing}
    env = os.environ if env is None else env
    interpolated = {}
    for key, value in raw.items():
        if key == "powerbi" and isinstance(value, dict):
            # Track omissions by subsection during interpolation: the same variable can
            # appear in both the scan settings and a binding map.
            section = {}
            for field, item in value.items():
                absent: list[str] = []
                section[field] = _interpolate_env(item, absent, env)
                powerbi_missing.extend(absent)
                if field in {"databases", "tables"}:
                    powerbi_mapping_missing.extend(absent)
            interpolated[key] = section
        else:
            interpolated[key] = _interpolate_env(value, lazy.get(key), env)
    try:
        cfg = StitchConfig.model_validate(interpolated)
    except ValidationError as exc:
        raise StitchConfigError(
            f"invalid stitch.yml: {exc.errors(include_input=False, include_url=False)}"
        ) from exc
    if cfg.metabase is not None:
        cfg.metabase.missing_env = missing
        cfg.metabase._api_key_env = _ENV_REF.fullmatch(api_key).group("name")
    if cfg.powerbi is not None:
        cfg.powerbi.missing_env = powerbi_missing
        cfg.powerbi.missing_mapping_env = powerbi_mapping_missing
    cfg._config_path = path.resolve()
    cfg.mend.missing_env = mend_missing
    return cfg


def _interpolate_env(value: Any, missing: list[str] | None, env: Mapping[str, str]) -> Any:
    """Substitute ${ENV_VAR} references; strict when missing is None, tolerant otherwise.

    Tolerant mode records unset variable names in `missing` and leaves the raw
    reference in place instead of raising.
    """
    if isinstance(value, str):

        def _sub(match: re.Match[str]) -> str:
            name = match.group("name")
            if name not in env:
                if missing is None:
                    raise StitchConfigError(
                        f"environment variable {name} is referenced in stitch.yml but not set"
                    )
                missing.append(name)
                return match.group(0)
            return env[name]

        return _ENV_REF.sub(_sub, value)
    if isinstance(value, dict):
        return {key: _interpolate_env(item, missing, env) for key, item in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(item, missing, env) for item in value]
    return value
