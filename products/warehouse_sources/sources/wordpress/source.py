from typing import Optional, cast

from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    detect,
)
from products.warehouse_sources.sources.wordpress._config import WordpressSourceConfig
from products.warehouse_sources.sources.wordpress.settings import ENDPOINTS, INCREMENTAL_FIELDS, WORDPRESS_ENDPOINTS
from products.warehouse_sources.sources.wordpress.wordpress import (
    CREDENTIALS_REQUIRED_ERROR,
    HOST_NOT_ALLOWED_ERROR,
    HTTP_NOT_ALLOWED_ERROR,
    TLS_CERTIFICATE_ERROR,
    WordpressResumeConfig,
    _has_credentials,
    edit_access_error,
    validate_credentials as validate_wordpress_credentials,
    wordpress_source,
)


def _lacks_required_credentials(config: WordpressSourceConfig, endpoint: str) -> bool:
    # Without credentials these tables always fail, so they start switched off.
    endpoint_config = WORDPRESS_ENDPOINTS.get(endpoint)
    return (
        endpoint_config is not None
        and endpoint_config.requires_credentials
        and not _has_credentials(config.username, config.application_password)
    )


@SourceRegistry.register
class WordpressSource(ResumableSource[WordpressSourceConfig, WordpressResumeConfig]):
    # NOTE: recall is low here. Most WordPress sites are not Composer projects,
    # so these signals only catch the installs that are.
    codebase_detection = detect(
        env=("^WORDPRESS_",),
        npm=("wpapi", "@wordpress/api-fetch", "@wordpress/scripts"),
        composer=(
            "johnpbloch/wordpress",
            "roots/wordpress",
            "johnpbloch/wordpress-core",
            "johnpbloch/wordpress-core-installer",
            "johnpbloch/wordpress-dev",
            "johnpbloch/wordpress-project",
            "roots/wordpress-core-installer",
            "roots/wordpress-full",
            "roots/wordpress-no-content",
            "roots/wordpress-packager",
        ),
    )

    supported_versions = ("v2",)
    default_version = "v2"
    api_docs_url = "https://developer.wordpress.org/rest-api/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.WORDPRESS

    @property
    def connection_host_fields(self) -> list[str]:
        # `site_url` is where any stored application password is sent; retargeting it must re-require
        # the credentials so a member can't point them at a server they control.
        return ["site_url"]

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.WORDPRESS,
            category=DataWarehouseSourceCategory.PRODUCTIVITY,
            label="WordPress",
            releaseStatus=ReleaseStatus.GA,
            caption="""Sync posts, pages, comments, media, categories, tags, users, post types, taxonomies, post statuses, patterns (blocks), and post, page and pattern revisions from a self-hosted WordPress site via the core REST API (`/wp-json/wp/v2`).

Enter your site URL (for example `https://example.com`). Public, published content syncs without credentials. Patterns and revisions need a username and application password for a user who can edit the content.

To sync private content or authenticate, create an [Application Password](https://wordpress.org/documentation/article/application-passwords/) under **Users > Profile > Application Passwords** and enter your username and that password. Application passwords require WordPress 5.6+ and an HTTPS site.""",
            iconPath="/static/services/wordpress.png",
            docsUrl="https://posthog.com/docs/cdp/sources/wordpress",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="site_url",
                        label="Site URL",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="https://example.com",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="username",
                        label="Username (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="admin",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="application_password",
                        label="Application password (optional)",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=False,
                        placeholder="xxxx xxxx xxxx xxxx xxxx xxxx",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error": "Invalid WordPress username or application password. Create a new application password and reconnect.",
            "403 Client Error": "Your WordPress credentials lack permission to read this data. Check the user's role and try again.",
            "404 Client Error": "WordPress returned 404 (Not Found) for this collection. The REST API or this specific endpoint (for example /users, which security plugins often block to prevent user enumeration) may be disabled or restricted on your site. Enable REST API access for it, or remove this table from the sync.",
            HOST_NOT_ALLOWED_ERROR: "The WordPress site URL is not allowed. Please use a publicly reachable site URL.",
            CREDENTIALS_REQUIRED_ERROR: "WordPress only shares revisions and patterns with signed-in users. Add a username and application password for a user who can edit posts and pages, or remove the revisions and blocks tables from the sync.",
            HTTP_NOT_ALLOWED_ERROR: "The WordPress site URL must use HTTPS when credentials are provided. Please update the site URL to use https://.",
            # A 2xx response whose body isn't JSON (an HTML error/login/maintenance page, often from
            # a security or caching plugin) can't be turned into rows by retrying. Matches the stable
            # prefix RESTClientNonRetryableError uses, not the variable URL that follows.
            "Non-JSON response from": "The WordPress site returned a non-JSON response (for example an HTML error, login, or maintenance page) instead of data. Confirm the REST API is enabled and reachable at this URL and isn't blocked by a security or caching plugin, then try again.",
            # The site's TLS certificate doesn't cover its own hostname — common on shared hosting
            # platforms whose default certificate doesn't include the customer's custom domain. The
            # cert is wrong every time, not just this request, so retrying can't help. Match the
            # exception class name that `ssl_match_hostname.match_hostname` raises, not the hostname
            # or cert names that follow it in the message.
            "CertificateError": "The WordPress site's TLS certificate doesn't match its domain. This is often caused by a hosting platform's default certificate not covering a custom domain. Ask your hosting provider to install a certificate for this domain, then try again.",
            # Raised by OpenSSL for any failed chain-of-trust check (self-signed, expired, untrusted
            # CA) once get_rows()'s own retries on requests.exceptions.ConnectionError (SSLError's
            # base class) are exhausted. The cert is wrong every time, not just this request, so
            # retrying can't help. Match the stable OpenSSL error code, not the reason text that
            # varies per cause.
            "CERTIFICATE_VERIFY_FAILED": TLS_CERTIFICATE_ERROR,
        }

    def get_retryable_errors(self) -> set[str]:
        # Raised by get_rows()'s fetch_page for a 429/5xx response, only once its own tenacity
        # retry budget (5 attempts with backoff) is already exhausted. The status code and URL
        # that follow are variable, so match the stable prefix only.
        return {"WordPress API error (retryable):"}

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.wordpress.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: WordpressSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=bool(INCREMENTAL_FIELDS.get(endpoint)),
                supports_append=bool(INCREMENTAL_FIELDS.get(endpoint)),
                incremental_fields=INCREMENTAL_FIELDS.get(endpoint, []),
                # Auto-enabling new tables reads only this flag, not get_endpoint_permissions.
                should_sync_default=not _lacks_required_credentials(config, endpoint),
            )
            for endpoint in ENDPOINTS
        ]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def get_endpoint_permissions(
        self, config: WordpressSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        permissions: dict[str, str | None] = {}
        probed: dict[str, str | None] = {}
        for endpoint in endpoints:
            endpoint_config = WORDPRESS_ENDPOINTS.get(endpoint)
            if _lacks_required_credentials(config, endpoint):
                permissions[endpoint] = CREDENTIALS_REQUIRED_ERROR
            elif endpoint_config is not None and endpoint_config.edit_context:
                # A fan-out child probes its parent listing, so blocks and block_revisions share one request.
                path = endpoint_config.parent_path or endpoint_config.path
                if path not in probed:
                    probed[path] = edit_access_error(
                        config.site_url, config.username, config.application_password, path, team_id
                    )
                permissions[endpoint] = probed[path]
            else:
                permissions[endpoint] = None
        return permissions

    def validate_credentials(
        self,
        config: WordpressSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_wordpress_credentials(config.site_url, config.username, config.application_password, team_id)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[WordpressResumeConfig]:
        return ResumableSourceManager[WordpressResumeConfig](inputs, WordpressResumeConfig)

    def source_for_pipeline(
        self,
        config: WordpressSourceConfig,
        resumable_source_manager: ResumableSourceManager[WordpressResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return wordpress_source(
            site_url=config.site_url,
            username=config.username,
            application_password=config.application_password,
            endpoint=inputs.schema_name,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            team_id=inputs.team_id,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            incremental_field=inputs.incremental_field,
        )
