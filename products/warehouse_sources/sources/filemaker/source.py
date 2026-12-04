from typing import Optional, cast

from products.warehouse_sources.sources.filemaker._config import FileMakerSourceConfig
from products.warehouse_sources.sources.filemaker.filemaker import (
    API_KEY_WRONG_DATABASE_ERROR,
    AUTH_FAILED_ERROR,
    DATABASE_NOT_OPEN_ERROR,
    FIELD_NOT_FOUND_ERROR,
    NON_JSON_RESPONSE_ERROR,
    TABLE_NOT_FOUND_ERROR,
    FileMakerAuth,
    FileMakerResumeConfig,
    count_rows,
    filemaker_source,
    hostname_of,
    incremental_fields_for,
    list_tables,
    primary_keys_for,
    validate_credentials as validate_filemaker_credentials,
)
from products.warehouse_sources.sources.filemaker.settings import ROWID, ROWMODID
from products.warehouse_sources.sources.sdk import (
    DataWarehouseSourceCategory,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceKey,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    ValidateDatabaseHostMixin,
    detect,
    source_key,
)

SOURCE_KEY = "FileMaker"


def _auth_from_config(config: FileMakerSourceConfig) -> FileMakerAuth:
    if config.auth_method.selection == "otto_api_key":
        return FileMakerAuth(uses_otto=True, api_key=config.auth_method.api_key)
    return FileMakerAuth(uses_otto=False, username=config.auth_method.username, password=config.auth_method.password)


@SourceRegistry.register
class FileMakerSource(ResumableSource[FileMakerSourceConfig, FileMakerResumeConfig], ValidateDatabaseHostMixin):
    codebase_detection = detect(
        env=("^FM_SERVER$", "^FM_DATABASE$", "^OTTO_API_KEY$", "^FILEMAKER_"),
        npm=("@proofkit/fmodata", "@proofkit/fmdapi"),
        pypi=("python-fmrest",),
    )

    # FileMaker's OData API has one version, carried in the `/fmi/odata/v4` path.
    api_docs_url = "https://help.claris.com/en/odata-guide/content/index.html"

    # Discovery reads `$Key` from `$metadata`, and every table has ROWID to fall back on.
    detects_primary_keys = True

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.DATABASES,
            label="FileMaker",
            keywords=["claris", "filemaker server", "fms", "odata", "ottofms"],
            releaseStatus=ReleaseStatus.BETA,
            caption="""Sync the tables of a hosted FileMaker database into the PostHog Data warehouse through FileMaker Server's OData API. Each table occurrence becomes its own warehouse table.

Enter the server address (e.g. `https://fms.example.com`) and the database (file) name. The server must be reachable over https from the public internet.

- **Username and password**: a FileMaker account whose privilege set has the `fmodata` extended privilege and can view the records you want to sync.
- **OttoFMS API key**: an OttoFMS Data API key for this database. Requests go through the OttoFMS proxy.

Container fields are not synced. Incremental syncs filter on a timestamp field on the server, such as the modification timestamp.""",
            iconPath="/static/warehouse-sources/filemaker/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/filemaker",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="host",
                        label="Server URL",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://fms.example.com",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="database",
                        label="Database",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="Contacts",
                        secret=False,
                    ),
                    SourceFieldSelectConfig(
                        name="auth_method",
                        label="Authentication method",
                        required=True,
                        defaultValue="basic",
                        options=[
                            SourceFieldSelectConfigOption(
                                label="Username and password",
                                value="basic",
                                fields=cast(
                                    list[FieldType],
                                    [
                                        SourceFieldInputConfig(
                                            name="username",
                                            label="Username",
                                            type=SourceFieldInputConfigType.TEXT,
                                            required=False,
                                            placeholder="",
                                            secret=False,
                                        ),
                                        SourceFieldInputConfig(
                                            name="password",
                                            label="Password",
                                            type=SourceFieldInputConfigType.PASSWORD,
                                            required=False,
                                            placeholder="",
                                            secret=True,
                                        ),
                                    ],
                                ),
                            ),
                            SourceFieldSelectConfigOption(
                                label="OttoFMS API key",
                                value="otto_api_key",
                                fields=cast(
                                    list[FieldType],
                                    [
                                        SourceFieldInputConfig(
                                            name="api_key",
                                            label="API key",
                                            type=SourceFieldInputConfigType.PASSWORD,
                                            required=False,
                                            placeholder="dk_...",
                                            secret=True,
                                        ),
                                    ],
                                ),
                            ),
                        ],
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            AUTH_FAILED_ERROR: "FileMaker rejected the credentials. Check them, and check that the account's privilege set has the fmodata extended privilege.",
            API_KEY_WRONG_DATABASE_ERROR: "The OttoFMS API key does not have access to this database. Use a key created for it.",
            DATABASE_NOT_OPEN_ERROR: "FileMaker Server could not open the database. Check that the file is hosted and its name is unchanged.",
            TABLE_NOT_FOUND_ERROR: "The FileMaker table was not found. It may have been renamed or deleted, or the account can no longer see it.",
            FIELD_NOT_FOUND_ERROR: "A FileMaker field this table syncs was not found. It may have been renamed or deleted. Refresh the table's columns.",
            NON_JSON_RESPONSE_ERROR: "FileMaker Server returned an unexpected response. Check that the server URL points at FileMaker Server.",
            "Invalid FileMaker Server URL": "The FileMaker Server URL is invalid. Enter the server's https address without a path.",
        }

    def get_schemas(
        self,
        config: FileMakerSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        auth = _auth_from_config(config)
        tables = list_tables(config.host, auth, config.database)
        if names is not None:
            names_set = set(names)
            tables = {name: table for name, table in tables.items() if name in names_set}

        schemas: list[SourceSchema] = []
        for name, table in sorted(tables.items()):
            columns = [(column.name, column.type_label, column.nullable) for column in table.syncable_columns]
            columns += [(ROWID, "number", False), (ROWMODID, "number", False)]
            schemas.append(
                SourceSchema(
                    name=name,
                    supports_incremental=True,
                    supports_append=True,
                    incremental_fields=incremental_fields_for(table),
                    columns=columns,
                    detected_primary_keys=primary_keys_for(table),
                    description=table.comment,
                    row_count=count_rows(config.host, auth, config.database, name) if with_counts else None,
                )
            )
        return schemas

    def validate_credentials(
        self,
        config: FileMakerSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            host_valid, host_error = self.is_database_host_valid(hostname_of(config.host), team_id)
        except ValueError as e:
            return False, str(e)
        if not host_valid:
            return False, host_error

        return validate_filemaker_credentials(config.host, _auth_from_config(config), config.database)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[FileMakerResumeConfig]:
        return ResumableSourceManager[FileMakerResumeConfig](inputs, FileMakerResumeConfig)

    def source_for_pipeline(
        self,
        config: FileMakerSourceConfig,
        resumable_source_manager: ResumableSourceManager[FileMakerResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        # Checked again at sync time, so a host changed after creation can't reach internal hosts.
        host_valid, host_error = self.is_database_host_valid(hostname_of(config.host), inputs.team_id)
        if not host_valid:
            raise ValueError(host_error or "Invalid FileMaker Server URL")

        return filemaker_source(
            host=config.host,
            auth=_auth_from_config(config),
            database=config.database,
            inputs=inputs,
            resumable_source_manager=resumable_source_manager,
        )
