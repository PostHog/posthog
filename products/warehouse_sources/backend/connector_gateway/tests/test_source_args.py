import inspect
import dataclasses
from collections.abc import Callable
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.warehouse_sources.backend.connector_gateway.contract import MalformedPayload
from products.warehouse_sources.backend.connector_gateway.source_args import (
    DescribePinnedSchemaArgs,
    GetConnectionMetadataArgs,
    GetEndpointPermissionsArgs,
    GetSchemasArgs,
    HostChecksArgs,
    ListCredentialAccountsArgs,
    ListOAuthAccountsArgs,
    PreviewResourceArgs,
    ValidateCredentialsArgs,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import _BaseSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    CredentialAccountsMixin,
    OAuthMixin,
    ValidateDatabaseHostMixin,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import CustomSource
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

# Each args class, the source method that reads it, and the fields that the request carries instead
# of the arguments of the method (the config and the team id are always sent in the request).
_METHOD_ARGS = [
    (
        "validate_credentials",
        ValidateCredentialsArgs,
        CustomSource.validate_credentials,
        {"access_method", "require_ssl"},
    ),
    (
        "validate_credentials_for_access_method",
        ValidateCredentialsArgs,
        PostgresSource.validate_credentials_for_access_method,
        {"source_id", "owner_user_id"},
    ),
    ("get_schemas", GetSchemasArgs, _BaseSource.get_schemas, set()),
    ("describe_pinned_schema", DescribePinnedSchemaArgs, _BaseSource.describe_pinned_schema, set()),
    ("get_endpoint_permissions", GetEndpointPermissionsArgs, _BaseSource.get_endpoint_permissions, set()),
    ("get_oauth_accounts", ListOAuthAccountsArgs, OAuthMixin.get_oauth_accounts, set()),
    ("get_credential_accounts", ListCredentialAccountsArgs, CredentialAccountsMixin.get_credential_accounts, set()),
    ("preview_resource", PreviewResourceArgs, CustomSource.preview_resource, set()),
    (
        "is_database_host_valid",
        HostChecksArgs,
        ValidateDatabaseHostMixin.is_database_host_valid,
        # The `check_ssh_tunnel` field selects the SSH tunnel check, which is another method.
        {"check_ssh_tunnel"},
    ),
]


class TestSourceArgs(SimpleTestCase):
    @parameterized.expand(
        [
            ("validate", ValidateCredentialsArgs, {"schema_name": "orders", "source_id": "s1", "owner_user_id": 3}),
            (
                "access_method",
                ValidateCredentialsArgs,
                {"access_method": "warehouse", "require_ssl": True, "schema_name": None, "api_version": "2024-01"},
            ),
            ("schemas", GetSchemasArgs, {"names": ["a", "b"], "force_refresh": True, "api_version": "v2"}),
            ("pinned", DescribePinnedSchemaArgs, {"name": "orders", "schema_metadata": {"k": ["v"]}}),
            ("permissions", GetEndpointPermissionsArgs, {"endpoints": ["a"], "api_version": None}),
            ("metadata", GetConnectionMetadataArgs, {"require_ssl": True}),
            (
                "hosts",
                HostChecksArgs,
                {"host": "db.example.com", "using_ssh_tunnel": False, "port": 5432, "source_type": "Postgres"},
            ),
            ("oauth", ListOAuthAccountsArgs, {"integration_id": 4, "search": "acme"}),
            ("credential_accounts", ListCredentialAccountsArgs, {"api_version": "v1"}),
            ("preview", PreviewResourceArgs, {"resource_name": "users", "max_rows": 5, "owner_user_id": 9}),
        ]
    )
    def test_args_survive_as_args_and_from_args(self, _name: str, args_class: Any, values: dict[str, Any]) -> None:
        args = args_class(**values)

        assert args_class.from_args(args.as_args()) == args
        assert {key: getattr(args, key) for key in values} == values

    @parameterized.expand(
        [
            ("validate", ValidateCredentialsArgs, {}),
            ("schemas", GetSchemasArgs, {"names": None, "force_refresh": False, "api_version": None}),
            ("metadata", GetConnectionMetadataArgs, {"require_ssl": False}),
            ("hosts", HostChecksArgs, {"host": None, "using_ssh_tunnel": None, "check_ssh_tunnel": True}),
            ("preview", PreviewResourceArgs, {"resource_name": "users", "max_rows": 10}),
        ]
    )
    def test_an_omitted_optional_arg_takes_the_default_of_the_source_method(
        self, _name: str, args_class: Any, expected: dict[str, Any]
    ) -> None:
        args = args_class.from_args({"resource_name": "users"} if args_class is PreviewResourceArgs else {})

        assert {key: getattr(args, key) for key in expected} == expected

    @parameterized.expand(
        [
            ("required_name_missing", DescribePinnedSchemaArgs, {}),
            ("required_endpoints_missing", GetEndpointPermissionsArgs, {}),
            ("required_integration_missing", ListOAuthAccountsArgs, {}),
            ("access_method_is_number", ValidateCredentialsArgs, {"access_method": 1}),
            ("schema_name_is_number", ValidateCredentialsArgs, {"schema_name": 4}),
            ("owner_is_bool", ValidateCredentialsArgs, {"owner_user_id": True}),
            ("names_hold_numbers", GetSchemasArgs, {"names": [1]}),
            ("require_ssl_is_text", GetConnectionMetadataArgs, {"require_ssl": "yes"}),
            ("metadata_is_list", DescribePinnedSchemaArgs, {"name": "a", "schema_metadata": []}),
            ("tunnel_flag_is_text", HostChecksArgs, {"using_ssh_tunnel": "no"}),
            ("max_rows_is_text", PreviewResourceArgs, {"resource_name": "a", "max_rows": "5"}),
        ]
    )
    def test_a_wrong_arg_is_refused(self, _name: str, args_class: Any, args: dict[str, Any]) -> None:
        with self.assertRaises(MalformedPayload):
            args_class.from_args(args)

    def test_an_arg_that_this_version_does_not_know_is_ignored(self) -> None:
        assert GetConnectionMetadataArgs.from_args({"require_ssl": True, "added_later": 1}).require_ssl is True

    @parameterized.expand([(name, args_class, method, carried) for name, args_class, method, carried in _METHOD_ARGS])
    def test_the_arg_names_are_the_keyword_names_of_the_source_method(
        self, _name: str, args_class: Any, method: Callable[..., Any], carried: set[str]
    ) -> None:
        method_parameters = set(inspect.signature(method).parameters) - {"self", "config", "team_id"}
        arg_names = {field.name for field in dataclasses.fields(args_class)} - carried

        assert arg_names <= method_parameters, f"{arg_names - method_parameters} are not parameters of the method"
