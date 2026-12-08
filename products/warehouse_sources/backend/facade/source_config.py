"""Source of truth for the data warehouse source-config contract.

Every import source describes its setup form with these models. The wizard endpoint and
the public catalog endpoint serialize them, and the frontend types are generated from
this module by drf-spectacular and Orval (``hogli build:openapi``). Change a model here
and rerun that command; do not hand-write the TypeScript counterparts.

Field names stay camelCase because they cross the wire to the frontend unchanged.
"""

from enum import StrEnum
from typing import Annotated, Any, Literal, Union

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, RootModel
from pydantic.json_schema import SkipJsonSchema, WithJsonSchema

from products.warehouse_sources.backend.facade.types import CDCEngine, SourceKey, source_key

__all__ = [
    "DataWarehouseSourceCategory",
    "ReleaseStatus",
    "SourceConfig",
    "SourceConfigMapResponse",
    "SourceConfigResponse",
    "SourceDocumentedTable",
    "SourceFieldConfig",
    "SourceFieldCredentialAccountSelectConfig",
    "SourceFieldFileUploadConfig",
    "SourceFieldFileUploadJsonFormatConfig",
    "SourceFieldInputConfig",
    "SourceFieldInputConfigType",
    "SourceFieldOauthAccountSelectConfig",
    "SourceFieldOauthConfig",
    "SourceFieldSSHTunnelConfig",
    "SourceFieldSelectConfig",
    "SourceFieldSelectConfigConverter",
    "SourceFieldSelectConfigOption",
    "SourceFieldSwitchGroupConfig",
    "SourceVersionDeprecation",
    "SuggestedTable",
]


def _require_type_field(schema: dict[str, Any]) -> None:
    """Keep the `type` discriminant required even though it has a default.

    Pydantic drops defaulted fields from `required`. The generated TS would then mark
    `type` optional and could not narrow the field-config union on it.
    """
    if "type" not in schema["properties"]:
        return
    required = {*schema.get("required", []), "type"}
    schema["required"] = [name for name in schema["properties"] if name in required]


_WIRE_MODEL_CONFIG = ConfigDict(extra="forbid", json_schema_extra=_require_type_field)

# Server-side storage metadata. Every top-level field is a connection field unless it opts out
# here, because a setting stored as a connection field still works, while a credential stored as
# a setting leaks. The flag stays out of the API payload and the OpenAPI schema, so the generated
# frontend types do not change.
SyncSettingFlag = Annotated[
    SkipJsonSchema[bool],
    Field(
        exclude=True,
        description=(
            "Marks a top-level field as a sync setting (what or how much to import) instead of a"
            " connection field (what is needed to authenticate or reach the vendor)."
        ),
    ),
]


# Server-side storage metadata, like `SyncSettingFlag`. A selector is an account chosen after the
# user authenticates (an ad account, a property, a site). Several sources can share one OAuth
# integration row, so the choice belongs to the source and not to the row. `oauth-account-select`
# and `credential-account-select` fields are selectors without the flag.
AccountSelectorFlag = Annotated[
    SkipJsonSchema[bool],
    Field(
        exclude=True,
        description=(
            "Marks a top-level field as an account selector: the account, property or site that the"
            " user chooses after authenticating. It stays with the source, not with the credentials."
        ),
    ),
]


class DataWarehouseSourceCategory(StrEnum):
    DATABASES = "Databases"
    FILE_STORAGE = "File storage"
    ADVERTISING = "Advertising"
    MARKETING___EMAIL = "Marketing & email"
    CRM = "CRM"
    SALES = "Sales"
    CUSTOMER_SUPPORT = "Customer support"
    PAYMENTS___BILLING = "Payments & billing"
    FINANCE___ACCOUNTING = "Finance & accounting"
    ANALYTICS = "Analytics"
    ENGINEERING___MONITORING = "Engineering & monitoring"
    PRODUCTIVITY = "Productivity"
    HR___RECRUITING = "HR & recruiting"
    COMMUNICATION = "Communication"
    E_COMMERCE = "E-commerce"


class ReleaseStatus(StrEnum):
    BETA = "beta"
    GA = "ga"
    # Deprecated alias of BETA so source PRs written before alpha was dropped still import.
    # Remove once no open PR uses it.
    ALPHA = "beta"

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        # The alias would otherwise list "beta" twice in the OpenAPI enum.
        schema = handler.resolve_ref_schema(handler(core_schema))
        schema["enum"] = list(dict.fromkeys(schema["enum"]))
        return schema


class SourceFieldInputConfigType(StrEnum):
    TEXT = "text"
    EMAIL = "email"
    SEARCH = "search"
    URL = "url"
    PASSWORD = "password"
    TIME = "time"
    NUMBER = "number"
    TEXTAREA = "textarea"


class SourceFieldSelectConfigConverter(StrEnum):
    STR_TO_INT = "str_to_int"
    STR_TO_BOOL = "str_to_bool"
    STR_TO_OPTIONAL_INT = "str_to_optional_int"


class SourceFieldSSHTunnelConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    label: str
    name: str
    type: Literal["ssh-tunnel"] = "ssh-tunnel"


class SourceFieldOauthConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    kind: str
    label: str
    name: str
    required: bool
    requiredScopes: str | None = None
    type: Literal["oauth"] = "oauth"


class SourceFieldOauthAccountSelectConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    hidden: bool | None = Field(
        default=None,
        description=(
            "Keep the field in the config tree (so its value parses and survives"
            " job_inputs redaction) without rendering it in the source form. Used for"
            " legacy fields that a newer field supersedes."
        ),
    )
    integrationField: str = Field(
        ...,
        description=("Name of the OAuth integration id field this account selector reads from."),
    )
    integrationKind: str = Field(
        ...,
        description="Integration kind to validate and route the account fetch through.",
    )
    label: str
    multiple: bool | None = Field(
        default=None,
        description=("Allow selecting multiple values; the field's payload value becomes string[]."),
    )
    name: str
    placeholder: str | None = None
    required: bool | None = None
    sync_setting: SyncSettingFlag = False
    type: Literal["oauth-account-select"] = "oauth-account-select"


class SourceFieldCredentialAccountSelectConfig(BaseModel):
    """Account picker for a source whose credentials are typed into the form, not held by an
    `Integration` row. Same `IntegrationAccount` shape and same picker as `oauth-account-select`;
    only where the credentials come from differs.

    `credentialFields` is the security boundary. The listing endpoint accepts those field names and
    no others, so the picker cannot be used to push arbitrary connection details into a source's
    client.
    """

    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    credentialFields: list[str] = Field(
        ...,
        description=(
            "Names of the sibling fields whose values the account listing needs. The form sends"
            " exactly these, and the listing endpoint accepts exactly these."
        ),
    )
    integrationField: str | None = Field(
        default=None,
        description=(
            "Name of an OAuth integration id field that lists the same accounts, for a source"
            " offering both a typed-in credential and a connected account. The form sends this"
            " instead of `credentialFields` when it holds a value, and the listing endpoint"
            " accepts it on the same allowlist."
        ),
    )
    itemLabel: str | None = Field(
        default=None,
        description=(
            "Plural noun for what the picker lists, used in its search and status text, for example"
            " `databases`. Defaults to `accounts`."
        ),
    )
    label: str
    name: str
    placeholder: str | None = None
    required: bool | None = None
    type: Literal["credential-account-select"] = "credential-account-select"


class SourceFieldInputConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    label: str
    name: str
    placeholder: str
    required: bool
    secret: bool = Field(
        ...,
        description=(
            "Marks this field as containing sensitive data. The value is stripped from"
            " API responses regardless of the rendering `type` (so a multi-line PEM"
            " blob can use `textarea` and still be redacted). Required: source authors"
            " must explicitly classify every field."
        ),
    )
    account_selector: AccountSelectorFlag = False
    sync_setting: SyncSettingFlag = False
    # Spelled out as a `Literal` of the enum members because pydantic infers a
    # discriminated union only from `Literal` discriminator fields. The stored value is
    # still a `SourceFieldInputConfigType` member.
    type: Literal[
        SourceFieldInputConfigType.TEXT,
        SourceFieldInputConfigType.EMAIL,
        SourceFieldInputConfigType.SEARCH,
        SourceFieldInputConfigType.URL,
        SourceFieldInputConfigType.PASSWORD,
        SourceFieldInputConfigType.TIME,
        SourceFieldInputConfigType.NUMBER,
        SourceFieldInputConfigType.TEXTAREA,
    ]


class SourceFieldFileUploadJsonFormatConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    format: Literal[".json"] = ".json"
    keys: Literal["*"] | list[str]


class SourceFieldFileUploadConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    fileFormat: SourceFieldFileUploadJsonFormatConfig
    label: str
    name: str
    required: bool
    type: Literal["file-upload"] = "file-upload"


class SourceFieldSelectConfigOption(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    fields: list["SourceFieldConfig"] | None = None
    label: str
    value: str


class SourceFieldSelectConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    converter: SourceFieldSelectConfigConverter | None = None
    defaultValue: str
    label: str
    multiple: bool | None = Field(
        default=None,
        description=("Allow selecting multiple values; the field's payload value becomes string[]."),
    )
    name: str
    options: list[SourceFieldSelectConfigOption]
    required: bool
    account_selector: AccountSelectorFlag = False
    sync_setting: SyncSettingFlag = False
    type: Literal["select"] = "select"


class SourceFieldSwitchGroupConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    default: str | float | bool
    fields: list["SourceFieldConfig"]
    label: str
    name: str
    account_selector: AccountSelectorFlag = False
    sync_setting: SyncSettingFlag = False
    type: Literal["switch-group"] = "switch-group"


# `SourceFieldInputConfig` accepts several `type` values and the other variants accept
# one each. Pydantic maps every value to its variant, so the generated schema narrows on
# `type` instead of making the reader try each variant in turn.
SourceFieldConfig = Annotated[
    Union[
        SourceFieldInputConfig,
        SourceFieldSwitchGroupConfig,
        SourceFieldSelectConfig,
        SourceFieldOauthConfig,
        SourceFieldOauthAccountSelectConfig,
        SourceFieldCredentialAccountSelectConfig,
        SourceFieldFileUploadConfig,
        SourceFieldSSHTunnelConfig,
    ],
    Field(discriminator="type"),
]

SourceFieldSelectConfigOption.model_rebuild()
SourceFieldSelectConfig.model_rebuild()
SourceFieldSwitchGroupConfig.model_rebuild()


# A plain string in the schema, not an enum: a plugin source names itself with a key that has no
# `ExternalDataSourceType` member, and the generated API clients must not change when a vendor is added.
# The validator still hands core keys back as their enum member.
SourceConfigName = Annotated[
    SourceKey,
    AfterValidator(source_key),
    WithJsonSchema({"type": "string"}),
]


class SuggestedTable(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    table: str
    tooltip: str | None = None


class SourceConfig(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    caption: str | None = None
    category: DataWarehouseSourceCategory | None = Field(
        default=None,
        description=(
            "Catalog bucket this source is grouped under in the new-source wizard."
            " Optional at the type level so partial/in-progress sources don't break,"
            " but every registered source must set one (enforced by a test)."
        ),
    )
    disabledReason: str | None = None
    docsUrl: str | None = None
    existingSource: bool | None = None
    featureFlag: str | None = None
    featured: bool | None = Field(
        default=False,
        description=("Whether this source should be prominently displayed in onboarding flows"),
    )
    fields: list[SourceFieldConfig]
    iconClassName: str | None = None
    iconPath: str
    keywords: list[str] | None = Field(
        default=None,
        description=(
            "Extra search terms (alternate spellings, acronyms) for the catalog search,"
            ' e.g. GoogleAnalytics → ["ga4", "ga"]. Matched alongside'
            " name/label/category."
        ),
    )
    label: str | None = None
    name: SourceConfigName
    permissionsCaption: str | None = None
    releaseStatus: ReleaseStatus | None = None
    suggestedTables: list[SuggestedTable] | None = Field(
        default=[],
        description="Tables to suggest enabling, with optional tooltip explaining why",
    )
    supportsColumnSelection: bool | None = Field(
        default=False,
        description=(
            "Whether the source-creation wizard should expose the per-column projection"
            " picker. Mirrors `SQLSource.supports_column_selection` so the wizard"
            " doesn't show a picker for drivers that ignore `enabled_columns` at sync"
            " time."
        ),
    )
    unreleasedSource: bool | None = None
    webhookFields: list[SourceFieldConfig] | None = None
    webhookManualOnly: bool | None = Field(
        default=None,
        description=(
            "If true, the source does not support automatic webhook registration via"
            " API (e.g. Slack, where the user must paste the URL into the source's app"
            " settings). Adjusts the setup UI copy to avoid promising automatic"
            " registration."
        ),
    )
    webhookSetupCaption: str | None = None


class SourceVersionDeprecation(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    version: str
    sunsetAt: str | None = Field(
        default=None,
        description="ISO date the vendor stops serving this version, or null when no date is announced.",
    )


class SourceDocumentedTable(BaseModel):
    model_config = _WIRE_MODEL_CONFIG
    name: str
    label: str
    description: str | None = None
    sync_methods: list[str]
    incremental_fields: list[str]
    primary_keys: list[str]
    resync_history_limit_days: int | None = Field(
        default=None,
        description=(
            "Days of history a resync of this table imports again, or null when a resync restores all"
            " the history the source has. A resync deletes the table first, so older rows are lost."
        ),
    )


class SourceConfigResponse(SourceConfig):
    """A `SourceConfig` plus the runtime metadata the two catalog endpoints add per source."""

    supportsColumnSelection: bool = Field(
        ...,
        description=(
            "Whether the source-creation wizard should expose the per-column projection"
            " picker. Mirrors `SQLSource.supports_column_selection` so the wizard"
            " doesn't show a picker for drivers that ignore `enabled_columns` at sync"
            " time."
        ),
    )
    versions: list[str] = Field(..., description="Vendor API version labels this source supports.")
    defaultVersion: str = Field(..., description="Version used when a source instance pins none.")
    apiDocsUrl: str | None = Field(
        default=None,
        description="Vendor API docs or changelog URL, or null when the vendor publishes none.",
    )
    deprecatedVersions: list[SourceVersionDeprecation]
    cdcEngine: CDCEngine | None = Field(
        default=None,
        description=(
            "Change data capture engine, which picks the CDC setup form and status panel. Null when"
            " the source has no CDC."
        ),
    )
    supportsXmin: bool = Field(
        default=False,
        description=(
            "Whether the source can sync tables with xmin replication. Each table still needs a"
            " primary key and a physical `xmin` column, which the schema API checks per table."
        ),
    )
    tables: list[SourceDocumentedTable] | None = Field(
        default=None,
        description=(
            "Credential-free documented table catalog, empty for SQL and file sources"
            " with user-defined schemas. The public endpoint sets it; the wizard omits"
            " it to keep its payload small."
        ),
    )


class SourceConfigMapResponse(RootModel[dict[str, SourceConfigResponse]]):
    """Map of source type identifier to its config, as both catalog endpoints return it."""

    root: dict[str, SourceConfigResponse]
