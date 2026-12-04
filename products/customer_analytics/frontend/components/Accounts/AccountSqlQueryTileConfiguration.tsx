import { useActions, useValues } from 'kea'
import { useId } from 'react'

import { LemonBanner, LemonLabel } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { SQLEditor, SQLEditorPanel } from 'scenes/data-warehouse/editor/SQLEditor'
import { SQLEditorMode } from 'scenes/data-warehouse/editor/sqlEditorModes'

import { ProductKey } from '~/queries/schema/schema-general'

import { ACCOUNT_SQL_QUERY_PLACEHOLDER, getAccountSqlQueryConnectionError } from './accountSqlQuery'
import { accountSqlQueryEditorLogic } from './accountSqlQueryEditorLogic'
import { AccountSqlQueryTile } from './AccountSqlQueryTile'
import type { AccountViewTileConfigEditorProps } from './accountViewTileConfig'

export function AccountSqlQueryTileConfiguration(props: AccountViewTileConfigEditorProps): JSX.Element {
    const id = useId()
    const tabId = `account-sql-${props.projectId}-${props.accountId}-${id}`
    const logic = accountSqlQueryEditorLogic({ ...props, tabId })
    const { account, accountLoading, accountLoadFailed, previewConfig, previewRevision } = useValues(logic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { runPreview, setVisualization, loadAccount } = useActions(logic)
    const connectionError = getAccountSqlQueryConnectionError(props.config.connectionId)
    const runDisabledReason = props.saving
        ? 'Saving changes'
        : accountLoading
          ? 'Loading the account'
          : !account?.external_id?.trim()
            ? 'This account needs an external ID before you can preview its query'
            : connectionError
    return (
        <div className="flex flex-col gap-2 ph-no-capture">
            {connectionError ? <LemonBanner type="error">{connectionError}</LemonBanner> : null}
            <LemonLabel
                info={
                    <>
                        Use {ACCOUNT_SQL_QUERY_PLACEHOLDER} to filter results to the current account. For example:{' '}
                        <code>SELECT * FROM system.accounts WHERE external_id = {ACCOUNT_SQL_QUERY_PLACEHOLDER}</code>.
                        For warehouse tables, compare it with the column that stores the account's external ID. Joins,
                        subqueries, and CTEs work too. Only the placeholder's presence is checked, so make sure the
                        query filters by it.
                        {featureFlags[FEATURE_FLAGS.CUSTOMER_ANALYTICS_SQL_CUSTOM_PROPERTY_PLACEHOLDERS] ? (
                            <>
                                {' '}
                                To use one of the account's custom properties, insert it from Placeholders, for example{' '}
                                <code>{'{custom_arr}'}</code>. A property with no value is NULL. Date values are text,
                                so wrap them in <code>toDateTime()</code> for date functions.
                            </>
                        ) : null}
                    </>
                }
            >
                SQL query
            </LemonLabel>
            {accountLoadFailed ? (
                <LemonBanner type="error" action={{ children: 'Try again', onClick: () => loadAccount() }}>
                    Could not load the account. Retry to preview this query.
                </LemonBanner>
            ) : null}
            <div className="h-64 min-h-0">
                <SQLEditor
                    tabId={tabId}
                    mode={SQLEditorMode.Embedded}
                    panel={SQLEditorPanel.Query}
                    hostProduct={ProductKey.CUSTOMER_ANALYTICS}
                    defaultShowDatabaseTree={false}
                    autoFocusQueryPane={false}
                    singleStatement
                    hideAgentHints
                    hideVariables
                    hideFilters
                    hideAiTools
                    connectionSelectorConfig={{
                        requireHogQL: true,
                        showSourceActions: false,
                    }}
                    allowRawSql={false}
                    captureQueryTelemetry={false}
                    onRunQuery={runPreview}
                    runQueryDisabledReason={runDisabledReason}
                    runQueryTooltip="Preview for this account"
                />
            </div>
            {previewConfig && account?.external_id && (
                <div className="min-h-80">
                    <LemonLabel>Preview for this account</LemonLabel>
                    <AccountSqlQueryTile
                        key={previewRevision}
                        projectId={props.projectId}
                        accountId={props.accountId}
                        externalId={account.external_id}
                        instanceId={`${tabId}-preview-${previewRevision}`}
                        initialConfig={previewConfig}
                        onVisualizationChange={setVisualization}
                    />
                </div>
            )}
        </div>
    )
}
