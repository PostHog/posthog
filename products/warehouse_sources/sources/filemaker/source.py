from typing import Optional, cast

import requests

from products.warehouse_sources.sources.filemaker._config import FileMakerSourceConfig
from products.warehouse_sources.sources.filemaker.filemaker import (
    API_KEY_WRONG_DATABASE_ERROR,
    AUTH_FAILED_ERROR,
    DATABASE_NOT_OPEN_ERROR,
    FIELD_NOT_FOUND_ERROR,
    NON_JSON_RESPONSE_ERROR,
    TABLE_NOT_FOUND_ERROR,
    FileMakerAuth,
    FileMakerODataError,
    FileMakerResumeConfig,
    count_rows,
    filemaker_source,
    hostname_of,
    incremental_fields_for,
    list_databases,
    list_tables,
    primary_keys_for,
    validate_credentials as validate_filemaker_credentials,
)
from products.warehouse_sources.sources.filemaker.settings import ROWID, ROWMODID
from products.warehouse_sources.sources.sdk import (
    CredentialAccountsMixin,
    DataWarehouseSourceCategory,
    FieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldCredentialAccountSelectConfig,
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


def _auth_from_config(config: FileMakerSourceConfig, *, infer_option: bool = False) -> FileMakerAuth:
    auth = config.auth_method
    # The database picker sends only the credentials its auth option names, not the option itself,
    # so for the picker an API key without a username means OttoFMS.
    inferred_otto = infer_option and bool(auth.api_key) and not auth.username
    if auth.selection == "otto_api_key" or inferred_otto:
        return FileMakerAuth(uses_otto=True, api_key=auth.api_key)
    return FileMakerAuth(uses_otto=False, username=auth.username, password=auth.password)


def _database(config: FileMakerSourceConfig) -> str:
    return (config.auth_method.database or "").strip()


def _database_picker(credential_fields: list[str]) -> SourceFieldCredentialAccountSelectConfig:
    """The database field of one auth option. It lists the databases those credentials can open."""
    return SourceFieldCredentialAccountSelectConfig(
        name="database",
        label="Database",
        # Optional on the form because each auth option declares its own copy. `validate_credentials`
        # requires a value.
        required=False,
        placeholder="Contacts",
        caption="Pick a database, or type its name if the list is empty.",
        credentialFields=["host", *credential_fields],
        itemLabel="databases",
    )


@SourceRegistry.register
class FileMakerSource(
    ResumableSource[FileMakerSourceConfig, FileMakerResumeConfig],
    CredentialAccountsMixin[FileMakerSourceConfig],
    ValidateDatabaseHostMixin,
):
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

Enter the server address (e.g. `https://fms.example.com`) and your credentials, then pick the database (file). The server must be reachable over https from the public internet.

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
                                        _database_picker(["username", "password"]),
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
                                        _database_picker(["api_key"]),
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
        tables = list_tables(config.host, auth, _database(config))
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
                    row_count=count_rows(config.host, auth, _database(config), name) if with_counts else None,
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

        if not _database(config):
            return False, "Pick or enter the FileMaker database"
        return validate_filemaker_credentials(config.host, _auth_from_config(config), _database(config))

    def get_credential_accounts(
        self, config: FileMakerSourceConfig, team_id: int, api_version: str | None = None
    ) -> list[IntegrationAccount]:
        """The databases the typed-in credentials can open, for the database picker."""
        auth = _auth_from_config(config, infer_option=True)
        if auth.missing_credentials_error():
            return []
        try:
            host_valid, host_error = self.is_database_host_valid(hostname_of(config.host), team_id)
        except ValueError as e:
            raise IntegrationAccountListingError(str(e)) from e
        if not host_valid:
            raise IntegrationAccountListingError(host_error or "Invalid FileMaker Server URL")
        try:
            databases = list_databases(config.host, auth)
        except FileMakerODataError as e:
            if str(e).startswith((AUTH_FAILED_ERROR, API_KEY_WRONG_DATABASE_ERROR)):
                raise IntegrationAccountListingError(
                    "FileMaker rejected the credentials, so the databases can't be listed. You can still type the database name."
                ) from e
            raise IntegrationAccountListingError(f"Could not list the FileMaker databases: {e}") from e
        except requests.RequestException as e:
            raise IntegrationAccountListingError(
                "Could not reach the FileMaker Server. Check the server URL and that it is reachable over https."
            ) from e
        return [IntegrationAccount(value=name, display_name=name) for name in databases]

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
            database=_database(config),
            inputs=inputs,
            resumable_source_manager=resumable_source_manager,
        )
