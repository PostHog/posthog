import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { FEATURE_FLAGS } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import {
    ADD_DIRECT_CONNECTION_PREFIX,
    CONFIGURE_SOURCES,
    type ConnectionSelectOptionGroup,
    type ConnectionSelectorConfig,
    POSTHOG_WAREHOUSE,
    connectionSelectorLogic,
    getConnectionSelectOptions,
    getConnectionSelectorValue,
    isConnectionSelectorRestricted,
} from 'products/data_warehouse/frontend/shared/logics/connectionSelectorLogic'

import { sqlEditorLogic } from './sqlEditorLogic'

export const MANAGED_TRINO_CONNECTION = 'managed_trino'

export interface ConnectionSelectorState {
    value: string | null
    groups: ConnectionSelectOptionGroup[]
    /** Whether "PostHog (Trino)" is listed under PostHog, and why it can't be picked if so. */
    showManagedTrino: boolean
    managedTrinoDisabledReason: string | undefined
    /** Restricted selectors hide source management and only list connections the config allows. */
    restricted: boolean
    /** The current value is listed but can't be picked, e.g. a connection the config no longer allows. */
    selectedOptionDisabled: boolean
    loadConnectionOptions: () => void
    select: (value: string | null) => void
}

export function useConnectionSelectorState(
    tabId: string,
    connectionSelectorConfig?: ConnectionSelectorConfig
): ConnectionSelectorState {
    const logic = sqlEditorLogic({ tabId })
    const { sourceQuery, selectedConnectionId } = useValues(logic)
    const { connectionOptions, connectionOptionsLoading, connectionOptionsLoadFailed, connectionSelectOptions } =
        useValues(connectionSelectorLogic())
    const { maybeLoadConnectionOptions } = useActions(connectionSelectorLogic())
    const { setSourceQuery, syncUrlWithQuery, setExecutionTarget } = useActions(logic)
    const { featureFlags } = useValues(featureFlagLogic)
    const hostedTrinoEnabled = !!featureFlags[FEATURE_FLAGS.MANAGED_TRINO_QUERY]
    const restricted = isConnectionSelectorRestricted(connectionSelectorConfig)
    const managedTrinoSelected = sourceQuery.source.executionTarget === MANAGED_TRINO_CONNECTION

    useOnMountEffect(() => {
        maybeLoadConnectionOptions()
    })

    // Strip the legacy top-level connectionId so source.connectionId stays canonical.
    const { connectionId: _legacyConnectionId, ...sourceQueryWithoutLegacyConnectionId } =
        sourceQuery as typeof sourceQuery & {
            connectionId?: string
        }

    const selectConnection = (connectionId: string | undefined): void => {
        // sqlEditorLogic's selectedConnectionId subscription re-enables raw SQL mode
        // for raw-only (supports_hogql=false) connections.
        setSourceQuery({
            ...sourceQueryWithoutLegacyConnectionId,
            source: {
                ...sourceQuery.source,
                executionTarget: undefined,
                connectionId,
                sendRawQuery: undefined,
            },
        } as typeof sourceQuery)
        syncUrlWithQuery()
    }

    const value = managedTrinoSelected
        ? MANAGED_TRINO_CONNECTION
        : getConnectionSelectorValue(
              connectionOptionsLoading || (restricted && connectionOptions === null),
              selectedConnectionId
          )
    const groups = getConnectionSelectOptions(
        connectionSelectOptions,
        connectionOptions,
        connectionOptionsLoading,
        managedTrinoSelected ? MANAGED_TRINO_CONNECTION : selectedConnectionId,
        connectionSelectorConfig,
        connectionOptionsLoadFailed
    )
    return {
        value,
        groups,
        showManagedTrino: !restricted && (hostedTrinoEnabled || managedTrinoSelected),
        managedTrinoDisabledReason: hostedTrinoEnabled
            ? undefined
            : 'PostHog (Trino) queries are not enabled for this organization',
        restricted,
        selectedOptionDisabled: groups.some((group) =>
            group.options.some((option) => option.value === value && option.disabledReason)
        ),
        loadConnectionOptions: maybeLoadConnectionOptions,
        select: (nextValue) => {
            if (
                restricted &&
                !groups.some((group) => group.options.some((option) => option.value === nextValue && !option.disabled))
            ) {
                return
            }
            if (nextValue === MANAGED_TRINO_CONNECTION) {
                setExecutionTarget(MANAGED_TRINO_CONNECTION)
                return
            }
            if (!nextValue || nextValue === POSTHOG_WAREHOUSE) {
                selectConnection(undefined)
                return
            }
            if (nextValue.startsWith(ADD_DIRECT_CONNECTION_PREFIX)) {
                const sourceType = nextValue.slice(ADD_DIRECT_CONNECTION_PREFIX.length)
                router.actions.push(urls.dataWarehouseSourceNew(sourceType, undefined, undefined, 'direct'))
                return
            }
            if (nextValue === CONFIGURE_SOURCES) {
                router.actions.push(urls.sources())
                return
            }
            selectConnection(nextValue)
        },
    }
}
