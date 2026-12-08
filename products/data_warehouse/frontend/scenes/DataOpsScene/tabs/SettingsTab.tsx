import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconCheck, IconRefresh, IconX } from '@posthog/icons'

import { CodeSnippet } from 'lib/components/CodeSnippet'
import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { LemonTag } from 'lib/lemon-ui/LemonTag'
import { Spinner } from 'lib/lemon-ui/Spinner'

import type {
    WarehouseConnectionApi,
    WarehouseStatusResponseStateEnumApi,
} from 'products/data_warehouse/frontend/generated/api.schemas'

import { dataWarehouseSceneLogic } from '../dataWarehouseSceneLogic'
import { HoglakeCredentials } from './HoglakeCredentials'
import { MyHoglakeCredentials } from './MyHoglakeCredentials'
import { TrinoConnectionDetails } from './TrinoConnectionDetails'
import { trinoCombinedStatus } from './trinoWarehouseStatus'
import type { TrinoCombinedState } from './trinoWarehouseStatus'
import { warehouseProvisioningLogic } from './warehouseProvisioningLogic'

function stateToTagType(state: WarehouseStatusResponseStateEnumApi): 'success' | 'warning' | 'danger' | 'default' {
    switch (state) {
        case 'ready':
            return 'success'
        case 'pending':
        case 'provisioning':
        case 'deleting':
            return 'warning'
        case 'failed':
            return 'danger'
        case 'deleted':
        default:
            return 'default'
    }
}

function combinedStateToTagType(state: TrinoCombinedState): 'success' | 'warning' | 'danger' | 'default' {
    if (state === 'not_enabled' || state === 'unavailable') {
        return 'warning'
    }
    return stateToTagType(state)
}

function combinedStateLabel(state: TrinoCombinedState): string {
    return state.replaceAll('_', ' ').toUpperCase()
}

function ConnectionDetails({ connection }: { connection: WarehouseConnectionApi }): JSX.Element {
    const { host, port, database, username } = connection
    const psqlCmd = `psql "host=${host} port=${port} dbname=${database} user=${username} sslmode=require"`

    return (
        <div className="border rounded p-4 space-y-3">
            <h3 className="mb-2">Connection details</h3>
            <div className="grid grid-cols-2 gap-3">
                <div>
                    <LemonLabel>Host</LemonLabel>
                    <CodeSnippet compact thing="host">
                        {host}
                    </CodeSnippet>
                </div>
                <div>
                    <LemonLabel>Port</LemonLabel>
                    <CodeSnippet compact thing="port">
                        {String(port)}
                    </CodeSnippet>
                </div>
                <div>
                    <LemonLabel>Database</LemonLabel>
                    <CodeSnippet compact thing="database">
                        {database}
                    </CodeSnippet>
                </div>
                <div>
                    <LemonLabel>Username</LemonLabel>
                    <CodeSnippet compact thing="username">
                        {username}
                    </CodeSnippet>
                </div>
            </div>
            <div>
                <LemonLabel>Connect with psql</LemonLabel>
                <CodeSnippet
                    compact
                    wrap
                    thing="psql command"
                    onCopy={() => posthog.capture('managed warehouse connection details copied')}
                >
                    {psqlCmd}
                </CodeSnippet>
            </div>
            <p className="text-muted text-xs mb-0">
                The password is shown only once, when you provision the warehouse. If you didn't save it, use "Reset
                password" below to generate a new one.
            </p>
        </div>
    )
}

export function SettingsTab(): JSX.Element {
    const {
        warehouseStatus,
        warehouseStatusLoading,
        warehouseStatusLoadFailed,
        isProvisioning,
        isDeprovisioning,
        isInProgress,
        deprovisionTakingLong,
        databaseName,
        databaseNameAvailable,
        databaseNameChecking,
        isValidDatabaseName,
        canProvision,
        canRetryProvision,
        retryDatabaseName,
        isResettingPassword,
        warehouseDomain,
        schemaName,
        isValidSchemaName,
        schemaNameAvailable,
        schemaNameChecking,
        isOnboardingTeam,
        canOnboardTeam,
        teamOnboarded,
        teamSchemaName,
    } = useValues(warehouseProvisioningLogic)
    const {
        loadWarehouseStatus,
        provisionWarehouse,
        deprovisionWarehouse,
        setDatabaseName,
        resetPassword,
        setSchemaName,
        onboardTeam,
    } = useActions(warehouseProvisioningLogic)
    const adminRestrictionReason = useRestrictedArea({
        scope: RestrictionScope.Organization,
        minimumAccessLevel: OrganizationMembershipLevel.Admin,
    })
    const { dataOpsVariant } = useValues(dataWarehouseSceneLogic)
    const isTrino = dataOpsVariant === 'trino'

    const hasWarehouse = warehouseStatus && warehouseStatus.state !== 'deleted'
    const isReady = warehouseStatus?.state === 'ready'
    const isFailed = warehouseStatus?.state === 'failed'
    const showProvisionForm = !hasWarehouse || isFailed
    const trinoStatus = isTrino && warehouseStatus ? trinoCombinedStatus(warehouseStatus) : null

    return (
        <div className="mt-4 space-y-4 max-w-160">
            <div>
                <h2 className="mb-2">Managed warehouse</h2>
                {!isReady && (
                    <p className="text-muted mb-4">This warehouse is shared by every project in the organization.</p>
                )}
            </div>

            {!warehouseStatus && warehouseStatusLoadFailed ? (
                <LemonBanner type="error">
                    <div className="flex items-center justify-between gap-2">
                        <span>Couldn't load the warehouse status.</span>
                        <LemonButton
                            type="secondary"
                            size="small"
                            icon={<IconRefresh />}
                            loading={warehouseStatusLoading}
                            onClick={() => loadWarehouseStatus()}
                            data-attr="retry-warehouse-status"
                        >
                            Try again
                        </LemonButton>
                    </div>
                </LemonBanner>
            ) : warehouseStatusLoading && !warehouseStatus ? (
                <div className="flex items-center gap-2">
                    <Spinner />
                    <span>Loading warehouse status...</span>
                </div>
            ) : showProvisionForm && adminRestrictionReason ? (
                <div className="space-y-4">
                    {isFailed && (
                        <LemonBanner type="error">
                            Provisioning failed: {warehouseStatus?.status_message || 'Unknown error'}
                        </LemonBanner>
                    )}
                    <div className="border rounded p-4 space-y-3">
                        {!isFailed && <h3 className="mb-0">Your organization doesn't have a warehouse yet</h3>}
                        <p className="text-muted text-xs mb-0">
                            {isFailed
                                ? 'Only organization admins can retry provisioning. Ask one to retry it here.'
                                : 'Only organization admins can provision it. Ask one to set it up here.'}
                        </p>
                    </div>
                </div>
            ) : showProvisionForm ? (
                <div className="space-y-4">
                    {isFailed && (
                        <LemonBanner type="error">
                            Provisioning failed: {warehouseStatus?.status_message || 'Unknown error'}
                        </LemonBanner>
                    )}
                    <div>
                        <LemonLabel>Warehouse name</LemonLabel>
                        <div className="flex items-center gap-2">
                            <LemonInput
                                value={databaseName}
                                onChange={setDatabaseName}
                                placeholder="my-warehouse"
                                fullWidth
                            />
                            {databaseName &&
                                isValidDatabaseName &&
                                (databaseNameChecking ? (
                                    <Spinner className="text-muted" />
                                ) : databaseNameAvailable === true ? (
                                    <IconCheck className="text-success text-xl" />
                                ) : (
                                    <IconX className="text-danger text-xl" />
                                ))}
                        </div>
                        {databaseName &&
                            isValidDatabaseName &&
                            !databaseNameChecking &&
                            databaseNameAvailable !== true && (
                                <p className="text-danger text-xs mt-1">
                                    {isFailed
                                        ? 'Availability checks are advisory during retry provisioning.'
                                        : databaseNameAvailable === false
                                          ? 'This database name is already taken.'
                                          : 'Unable to verify database name availability.'}
                                </p>
                            )}
                        {databaseName && !isValidDatabaseName && (
                            <p className="text-danger text-xs mt-1">
                                Must be 3-63 characters: lowercase letters, numbers, and hyphens, starting with a letter
                                and ending with a letter or number.
                            </p>
                        )}
                        {isTrino ? (
                            (!databaseName ||
                                (isValidDatabaseName && (databaseNameChecking || databaseNameAvailable === true))) && (
                                <p className="text-muted text-xs mt-1">
                                    Your warehouse name is used in your connection host and catalog. Connection details
                                    appear here once the warehouse is ready.
                                </p>
                            )
                        ) : databaseName &&
                          isValidDatabaseName &&
                          !databaseNameChecking &&
                          databaseNameAvailable === true &&
                          warehouseDomain ? (
                            <p className="text-muted text-xs mt-1">
                                Your warehouse will be available at{' '}
                                <code>
                                    {databaseName}.dw.{warehouseDomain}
                                </code>
                                . You always connect with <code>dbname=ducklake</code>.
                            </p>
                        ) : !databaseName ||
                          (isValidDatabaseName && (databaseNameChecking || databaseNameAvailable === true)) ? (
                            <p className="text-muted text-xs mt-1">
                                Unique name for your warehouse. It becomes the subdomain of your connection host (e.g.{' '}
                                <code>my-warehouse.dw.{warehouseDomain ?? 'us.postwh.com'}</code>). You always connect
                                with <code>dbname=ducklake</code>.
                            </p>
                        ) : null}
                    </div>
                    <div>
                        <LemonLabel>Schema name</LemonLabel>
                        <LemonInput value={schemaName} onChange={setSchemaName} placeholder="my_project" fullWidth />
                        {schemaName && !isValidSchemaName ? (
                            <p className="text-danger text-xs mt-1">
                                Use lowercase letters, numbers, and underscores only (max 63 characters).
                            </p>
                        ) : (
                            <p className="text-muted text-xs mt-1">
                                This project's data lands in its own schema in the warehouse. Other projects pick their
                                own schema when they join. Unlike the project name, the schema name cannot be changed
                                later.
                            </p>
                        )}
                    </div>
                    <LemonButton
                        type="primary"
                        loading={isProvisioning}
                        disabledReason={
                            isFailed
                                ? !canRetryProvision
                                    ? 'Enter a valid database name and schema name'
                                    : undefined
                                : !canProvision
                                  ? 'Enter an available database name and schema name'
                                  : undefined
                        }
                        onClick={() => {
                            LemonDialog.open({
                                title: isFailed
                                    ? 'Retry managed warehouse provisioning?'
                                    : 'Provision managed warehouse?',
                                description:
                                    'This will create a managed warehouse for your organization, shared by every project in it. Should take less than 5 minutes.',
                                primaryButton: {
                                    children: isFailed ? 'Retry provisioning' : 'Provision',
                                    onClick: () => provisionWarehouse({ databaseName: retryDatabaseName, schemaName }),
                                },
                                secondaryButton: {
                                    children: 'Cancel',
                                },
                            })
                        }}
                        data-attr={isFailed ? 'retry-provision-warehouse' : 'provision-warehouse'}
                    >
                        {isFailed ? 'Retry provisioning' : 'Provision warehouse'}
                    </LemonButton>
                </div>
            ) : (
                <div className="space-y-4">
                    {warehouseStatusLoadFailed && (
                        <LemonBanner type="warning">
                            <div className="flex items-center justify-between gap-2">
                                <span>Couldn't refresh the warehouse status, so this page may be out of date.</span>
                                <LemonButton
                                    type="secondary"
                                    size="small"
                                    icon={<IconRefresh />}
                                    loading={warehouseStatusLoading}
                                    onClick={() => loadWarehouseStatus()}
                                    data-attr="retry-warehouse-status-refresh"
                                >
                                    Try again
                                </LemonButton>
                            </div>
                        </LemonBanner>
                    )}

                    {isReady && teamOnboarded === null && (
                        <LemonBanner type="warning">
                            Couldn't check whether this project has joined the warehouse. Retrying...
                        </LemonBanner>
                    )}

                    {(trinoStatus ? trinoStatus.inProgress : isInProgress) && (
                        <LemonBanner type={deprovisionTakingLong ? 'warning' : 'info'}>
                            <div className="flex items-center gap-2">
                                <Spinner />
                                <span>
                                    {(trinoStatus ? trinoStatus.message : warehouseStatus?.status_message) ||
                                        (warehouseStatus?.state === 'deleting'
                                            ? 'Deprovisioning in progress...'
                                            : 'Provisioning in progress...')}
                                </span>
                            </div>
                            {deprovisionTakingLong && (
                                <p className="text-muted text-xs mt-2 mb-0">
                                    Teardown is taking longer than usual. It keeps retrying until the warehouse is fully
                                    removed, so this will finish on its own. You can safely leave this page.
                                </p>
                            )}
                        </LemonBanner>
                    )}

                    {trinoStatus && !trinoStatus.inProgress && trinoStatus.message && (
                        <LemonBanner type={trinoStatus.state === 'failed' ? 'error' : 'warning'}>
                            {trinoStatus.message}
                        </LemonBanner>
                    )}

                    <div className="border rounded px-4 pt-4 pb-3 space-y-2">
                        <div className="flex items-center justify-between">
                            <h3 className="mb-0">Status</h3>
                            {trinoStatus ? (
                                <LemonTag type={combinedStateToTagType(trinoStatus.state)}>
                                    {combinedStateLabel(trinoStatus.state)}
                                </LemonTag>
                            ) : (
                                <LemonTag type={stateToTagType(warehouseStatus!.state)}>
                                    {warehouseStatus!.state.toUpperCase()}
                                </LemonTag>
                            )}
                        </div>

                        {(trinoStatus ? trinoStatus.readyAt : warehouseStatus!.ready_at) && (
                            <p className="text-muted text-xs">
                                Ready since:{' '}
                                {new Date(
                                    (trinoStatus ? trinoStatus.readyAt : warehouseStatus!.ready_at)!
                                ).toLocaleString()}
                            </p>
                        )}
                    </div>

                    {isTrino
                        ? isReady &&
                          teamOnboarded &&
                          trinoStatus?.state === 'ready' &&
                          (warehouseStatus?.trino?.connection ? (
                              <TrinoConnectionDetails
                                  connection={warehouseStatus.trino.connection}
                                  schemaName={teamSchemaName}
                                  sharedHoglakeSchema={warehouseStatus.trino.shared_hoglake_schema}
                              />
                          ) : (
                              <p className="text-muted text-xs mb-0">
                                  Connection details are temporarily unavailable. Refresh to try again.
                              </p>
                          ))
                        : isReady &&
                          teamOnboarded &&
                          warehouseStatus?.connection && <ConnectionDetails connection={warehouseStatus.connection} />}

                    {/* Hoglake credentials reach only a hoglake catalog: a DuckLake one has nothing behind them. */}
                    {isTrino && isReady && trinoStatus?.state === 'ready' && warehouseStatus?.trino?.hoglake && (
                        <>
                            <MyHoglakeCredentials />
                            <HoglakeCredentials />
                        </>
                    )}

                    {isReady && teamOnboarded === false && adminRestrictionReason && (
                        <div className="border rounded p-4 space-y-3">
                            <h3 className="mb-0">Your organization's warehouse is running</h3>
                            <p className="text-muted text-xs mb-0">
                                This project isn't part of it yet. Ask an organization admin to enable it here.
                            </p>
                        </div>
                    )}

                    {isReady && teamOnboarded === false && !adminRestrictionReason && (
                        <div className="border rounded p-4 space-y-3">
                            <h3 className="mb-0">Your organization's warehouse is running</h3>
                            <p className="text-muted text-xs mb-0">
                                This project isn't part of it yet. Pick a schema name to enable it. The project's data
                                lands in its own schema so it doesn't mix with other projects. Unlike the project name,
                                the schema name cannot be changed later.
                            </p>
                            <div>
                                <LemonLabel>Schema name</LemonLabel>
                                <div className="flex items-center gap-2">
                                    <LemonInput
                                        value={schemaName}
                                        onChange={setSchemaName}
                                        placeholder="my_project"
                                        fullWidth
                                    />
                                    {schemaName &&
                                        isValidSchemaName &&
                                        (schemaNameChecking ? (
                                            <Spinner className="text-muted" />
                                        ) : schemaNameAvailable === true ? (
                                            <IconCheck className="text-success text-xl" />
                                        ) : (
                                            <IconX className="text-danger text-xl" />
                                        ))}
                                </div>
                                {schemaName && !isValidSchemaName && (
                                    <p className="text-danger text-xs mt-1">
                                        Use lowercase letters, numbers, and underscores only (max 63 characters).
                                    </p>
                                )}
                                {schemaName &&
                                    isValidSchemaName &&
                                    !schemaNameChecking &&
                                    schemaNameAvailable !== true && (
                                        <p className="text-danger text-xs mt-1">
                                            {schemaNameAvailable === false
                                                ? 'This schema name is already used by another project in your organization.'
                                                : 'Unable to verify schema name availability.'}
                                        </p>
                                    )}
                            </div>
                            <LemonButton
                                type="primary"
                                loading={isOnboardingTeam}
                                disabledReason={!canOnboardTeam ? 'Enter an available schema name' : undefined}
                                onClick={() => onboardTeam({ schemaName })}
                                data-attr="onboard-warehouse-team"
                            >
                                Enable this project
                            </LemonButton>
                        </div>
                    )}

                    {isReady && teamOnboarded && (
                        <div className="border rounded p-4 space-y-3">
                            <h3 className="mb-0">Warehouse schema for this project</h3>
                            <p className="text-muted text-xs mb-0">
                                This project's data lands in the <code>{teamSchemaName ?? 'unknown'}</code> schema. The
                                schema name cannot be changed.
                            </p>
                        </div>
                    )}

                    <div className="flex gap-2">
                        {isReady && teamOnboarded && (
                            <LemonButton
                                type="secondary"
                                loading={isResettingPassword}
                                disabledReason={adminRestrictionReason ?? undefined}
                                onClick={() => {
                                    LemonDialog.open({
                                        title: 'Reset root password?',
                                        description: isTrino
                                            ? 'This will generate a new password and invalidate the current one. The new password can take up to five minutes to apply. Make sure to save it.'
                                            : 'This will generate a new password and invalidate the current one. Make sure to save the new password.',
                                        primaryButton: {
                                            children: 'Reset password',
                                            onClick: () => resetPassword(),
                                        },
                                        secondaryButton: {
                                            children: 'Cancel',
                                        },
                                    })
                                }}
                                data-attr="reset-warehouse-password"
                            >
                                Reset password
                            </LemonButton>
                        )}
                        {isReady && (
                            <LemonButton
                                type="secondary"
                                status="danger"
                                loading={isDeprovisioning}
                                disabledReason={adminRestrictionReason ?? undefined}
                                onClick={() => {
                                    LemonDialog.open({
                                        title: 'Deprovision managed warehouse?',
                                        description:
                                            'This will delete the managed warehouse for your organization and every project in it. This action cannot be undone.',
                                        primaryButton: {
                                            children: 'Deprovision',
                                            status: 'danger',
                                            onClick: () => deprovisionWarehouse(),
                                        },
                                        secondaryButton: {
                                            children: 'Cancel',
                                        },
                                    })
                                }}
                                data-attr="deprovision-warehouse"
                            >
                                Deprovision warehouse
                            </LemonButton>
                        )}
                    </div>
                </div>
            )}
        </div>
    )
}
