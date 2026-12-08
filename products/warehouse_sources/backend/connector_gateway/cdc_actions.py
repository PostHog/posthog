"""The `cdc.*` actions: run one operation of the source's CDC adapter on a `CDCTarget`, and answer with the result model.

The target holds the config, the stored `cdc_*` settings and the SSL requirement that Django sent, so no
operation reads a source row. Django stores the `cdc_*` fields that a call returns. A call that raises comes
back as a `SourceError` whose user message is `str(error)`, which the views put after their own sentence.
"""

from collections.abc import Callable, Mapping
from typing import Any, Literal, cast

from products.warehouse_sources.backend.connector_gateway.classification import (
    Classifier,
    classify_cdc_unsupported,
    make_add_table_classifier,
    make_cdc_classifier,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ActionResult,
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectorAction,
    NoResult,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import (
    SourceActionOutcome,
    args_of,
    run_action_handlers,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import SourceCall, SourceCallFailed, source_call
from products.warehouse_sources.backend.connector_gateway.source_models import to_json_object
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import (
    CDCSourceAdapter,
    CDCUnsupportedSourceTypeError,
    get_cdc_adapter_for_type,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCConfig

DEFAULT_CDC_SCHEMA = "public"


def run_cdc_action(request: ActionRequest) -> SourceActionOutcome:
    return run_action_handlers(request, _HANDLERS, family="cdc")


def _adapter(request: ActionRequest) -> CDCSourceAdapter[CDCConfig]:
    try:
        return get_cdc_adapter_for_type(request.config.source_type)
    except CDCUnsupportedSourceTypeError as error:
        raise SourceCallFailed(classify_cdc_unsupported(error)) from error


def _target(
    prepared: SourceCall,
    request: ActionRequest,
    *,
    source_id: str | None,
    cdc_settings: Mapping[str, Any],
    require_ssl: bool,
    default_schema: str = DEFAULT_CDC_SCHEMA,
) -> CDCTarget:
    return CDCTarget(
        source_id=source_id,
        source_type=request.config.source_type,
        team_id=prepared.team_id,
        config=prepared.config,
        require_ssl=require_ssl,
        cdc_settings=dict(cdc_settings),
        default_schema=default_schema,
    )


def _check_prerequisites(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcCheckPrerequisitesArgs)
    adapter = _adapter(request)
    with source_call(request, classifier=make_cdc_classifier(adapter)) as prepared:
        if args.source_id is None:
            # The source does not exist yet, so its class runs the check on the config alone.
            source = prepared.source
            if not isinstance(source, CDCSourceMixin):
                raise CDCUnsupportedSourceTypeError(
                    f"CDC is not supported for source type: {request.config.source_type}"
                )
            errors = source.check_cdc_prerequisites(
                prepared.config,
                management_mode=args.management_mode,
                tables=list(args.tables),
                setup=dict(args.setup),
                require_ssl=args.require_ssl,
                team_id=prepared.team_id,
            )
        else:
            target = _target(
                prepared,
                request,
                source_id=args.source_id,
                cdc_settings={},
                require_ssl=args.require_ssl,
                default_schema=args.default_schema,
            )
            errors = adapter.validate_prerequisites(
                target,
                management_mode=cast(Literal["posthog", "self_managed"], args.management_mode),
                tables=list(args.tables),
                schema=args.default_schema,
                setup=dict(args.setup),
            )
    return CdcPrerequisitesResult(errors=list(errors))


def _get_status(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcSourceArgs)
    adapter = _adapter(request)
    with source_call(request, classifier=make_cdc_classifier(adapter)) as prepared:
        status = adapter.get_status(
            _target(
                prepared,
                request,
                source_id=args.source_id,
                cdc_settings=args.cdc_settings,
                require_ssl=args.require_ssl,
            )
        )
    return CdcStatusResult.model_validate(to_json_object(status))


def _setup_resources(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcSetupResourcesArgs)
    adapter = _adapter(request)
    with source_call(request, classifier=make_cdc_classifier(adapter)) as prepared:
        fields, error = adapter.setup_resources(
            _target(prepared, request, source_id=args.source_id, cdc_settings={}, require_ssl=args.require_ssl),
            dict(args.setup),
        )
    return CdcSourceFieldsResult(source_fields=to_json_object(fields), error=error)


def _cleanup_resources(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcSourceArgs)
    adapter = _adapter(request)
    with source_call(request, classifier=make_cdc_classifier(adapter)) as prepared:
        adapter.cleanup_resources(
            _target(
                prepared,
                request,
                source_id=args.source_id,
                cdc_settings=args.cdc_settings,
                require_ssl=args.require_ssl,
            )
        )
    return NoResult()


def _recreate_stream(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcRecreateStreamArgs)
    adapter = _adapter(request)
    with source_call(request, classifier=make_cdc_classifier(adapter)) as prepared:
        fields = adapter.recreate_stream(
            _target(
                prepared,
                request,
                source_id=args.source_id,
                cdc_settings=args.cdc_settings,
                require_ssl=args.require_ssl,
                default_schema=args.default_schema,
            ),
            list(args.tables),
        )
    return CdcSourceFieldsResult(source_fields=to_json_object(fields))


def _alter_tables(request: ActionRequest) -> ActionResult:
    args = args_of(request, CdcAlterTablesArgs)
    adapter = _adapter(request)
    # Adding a table raises when the table cannot join, and a customer can fix most reasons. A removal is best effort.
    classifier: Classifier = make_add_table_classifier(adapter) if args.add else make_cdc_classifier(adapter)
    with source_call(request, classifier=classifier) as prepared:
        target = _target(
            prepared,
            request,
            source_id=args.source_id,
            cdc_settings=args.cdc_settings,
            require_ssl=args.require_ssl,
            default_schema=args.default_schema,
        )
        if args.add:
            adapter.add_table(target, args.table_schema, args.table, list(args.active_cdc_tables))
        else:
            adapter.remove_table(target, args.table_schema, args.table)
    return NoResult()


_HANDLERS: dict[ConnectorAction, Callable[[ActionRequest], ActionResult]] = {
    ConnectorAction.CDC_CHECK_PREREQUISITES: _check_prerequisites,
    ConnectorAction.CDC_GET_STATUS: _get_status,
    ConnectorAction.CDC_SETUP_RESOURCES: _setup_resources,
    ConnectorAction.CDC_CLEANUP_RESOURCES: _cleanup_resources,
    ConnectorAction.CDC_RECREATE_STREAM: _recreate_stream,
    ConnectorAction.CDC_ALTER_TABLES: _alter_tables,
}

__all__ = ["run_cdc_action"]
