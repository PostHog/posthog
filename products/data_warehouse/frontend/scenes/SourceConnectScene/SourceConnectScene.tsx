import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { combineUrl } from 'kea-router'
import type { ReactNode } from 'react'

import { IconArrowLeft, IconQuestion } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { Logo } from 'lib/brand'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonMarkdown } from 'lib/lemon-ui/LemonMarkdown'
import { AuthSceneBackdrop } from 'scenes/authentication/shared/authScene/AuthSceneBackdrop'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SourceFormComponent } from '../../shared/components/forms/SourceForm'
import { MigrationPrefillConfirm } from '../../shared/components/MigrationPrefillConfirm'
import { SourceIcon } from '../../shared/components/SourceIcon'
import { SourceConnectIndex } from './SourceConnectIndex'
import { RETURN_TO_INDEX, RETURN_TO_PARAM, sourceConnectSceneLogic } from './sourceConnectSceneLogic'

export const scene: SceneExport = {
    component: SourceConnectScene,
    logic: sourceConnectSceneLogic,
}

// Chromeless, like the OAuth consent page, because people arrive from an agent or a terminal to do one thing.
function ConnectLayout({ children }: { children: ReactNode }): JSX.Element {
    return (
        <AuthSceneBackdrop className="h-full overflow-y-auto py-6 px-4">
            <div className="flex flex-col gap-4 w-full max-w-2xl mx-auto">
                <span className="AuthScene__logo shrink-0 block mx-auto">
                    <Logo size="lg" />
                </span>
                <div className="AuthScene__card flex flex-col gap-4 p-6">{children}</div>
            </div>
        </AuthSceneBackdrop>
    )
}

export function SourceConnectScene(): JSX.Element {
    const { kind } = useValues(sourceConnectSceneLogic)

    return <ConnectLayout>{kind ? <SourceConnectForm /> : <SourceConnectIndex />}</ConnectLayout>
}

function SourceConnectForm(): JSX.Element {
    const {
        kind,
        returnToIndex,
        sourceConfig,
        storedCredential,
        availableSourcesLoading,
        isCredentialsFormSubmitting,
        migrationParams,
        migrationPrefillLoading,
        migrationPrefill,
        prefillConfirmed,
    } = useValues(sourceConnectSceneLogic)
    const { setCredentialsFormValue } = useActions(sourceConnectSceneLogic)

    // Wait for the migration prefill, so it never lands on top of what the user typed.
    if (availableSourcesLoading || migrationPrefillLoading) {
        return <LemonSkeleton />
    }

    if (!sourceConfig) {
        return (
            <LemonBanner type="error" action={{ children: 'Browse sources', to: urls.dataWarehouseSourceNew() }}>
                {kind ? "This link names a source we don't support." : "This link doesn't say which source to connect."}{' '}
                Choose your source from the full list to set it up.
            </LemonBanner>
        )
    }

    const sourceLabel = sourceConfig.label ?? sourceConfig.name

    return (
        <>
            {returnToIndex && (
                <div>
                    <LemonButton
                        type="tertiary"
                        size="small"
                        icon={<IconArrowLeft />}
                        to={urls.dataWarehouseSourceConnect()}
                        data-attr="warehouse-connect-back-to-index"
                    >
                        All found sources
                    </LemonButton>
                </div>
            )}
            <div>
                <h1 className="text-xl font-semibold mb-1">Connect {sourceLabel}</h1>
                {!storedCredential && (
                    <p className="text-secondary text-sm m-0">
                        {returnToIndex
                            ? `Connect your ${sourceLabel} account or enter its credentials. PostHog stores them encrypted and creates the source when you save.`
                            : `Connect your ${sourceLabel} account or enter its credentials. Everything you submit is stored encrypted, kept only until the source is created (at most 24 hours), and never shared with anyone, including the assistant that sent you here.`}
                    </p>
                )}
            </div>
            <div>
                {storedCredential ? (
                    <LemonBanner type="success">
                        <p className="font-semibold mb-1">{sourceLabel} credentials saved. You can close this tab.</p>
                        <p className="m-0 text-sm">
                            The source doesn't exist yet, so it won't show in your sources list. Return to your chat and
                            let the assistant know you're done, and it will finish the setup. Credential id:{' '}
                            <code>{storedCredential.credential_id}</code>.
                        </p>
                    </LemonBanner>
                ) : (
                    <Form
                        logic={sourceConnectSceneLogic}
                        formKey="credentialsForm"
                        enableFormOnSubmit
                        className="space-y-4"
                    >
                        <div className="flex items-center gap-2">
                            <SourceIcon type={sourceConfig.name} size="small" />
                            <span className="font-semibold">{sourceLabel}</span>
                        </div>
                        {(sourceConfig.permissionsCaption || sourceConfig.docsUrl) && (
                            <div className="flex flex-row items-center gap-1">
                                {sourceConfig.permissionsCaption && (
                                    <Tooltip
                                        title={
                                            <LemonMarkdown className="text-sm">
                                                {sourceConfig.permissionsCaption}
                                            </LemonMarkdown>
                                        }
                                        interactive
                                    >
                                        <LemonTag type="muted" size="small">
                                            Permissions required <IconQuestion />
                                        </LemonTag>
                                    </Tooltip>
                                )}
                                {sourceConfig.permissionsCaption && sourceConfig.docsUrl && <span>&nbsp;|&nbsp;</span>}
                                {sourceConfig.docsUrl && (
                                    <Link to={sourceConfig.docsUrl} target="_blank">
                                        View docs
                                    </Link>
                                )}
                            </div>
                        )}
                        {migrationPrefill && <SourceMigrationPrefillConfirm sourceName={sourceConfig.name} />}
                        <SourceFormComponent
                            sourceConfig={sourceConfig}
                            lockedValues={migrationPrefill ?? undefined}
                            showPrefix={false}
                            showDescription={false}
                            showAccessMethodSelector={false}
                            showCdcConfig={false}
                            setSourceConnectionDetailsValue={setCredentialsFormValue}
                            oauthRedirectUrl={
                                combineUrl(urls.dataWarehouseSourceConnect(sourceConfig.name), {
                                    ...(migrationParams
                                        ? {
                                              migration_id: migrationParams.migrationId,
                                              migration_item_id: migrationParams.itemId,
                                          }
                                        : {}),
                                    ...(returnToIndex ? { [RETURN_TO_PARAM]: RETURN_TO_INDEX } : {}),
                                }).url
                            }
                        />
                        <LemonButton
                            type="primary"
                            htmlType="submit"
                            loading={isCredentialsFormSubmitting}
                            disabledReason={
                                isCredentialsFormSubmitting
                                    ? 'Saving…'
                                    : migrationPrefill && !prefillConfirmed
                                      ? 'Confirm the server above first'
                                      : undefined
                            }
                        >
                            {returnToIndex ? 'Save and create source' : 'Save credentials'}
                        </LemonButton>
                    </Form>
                )}
            </div>
        </>
    )
}

function SourceMigrationPrefillConfirm({ sourceName }: { sourceName: string }): JSX.Element {
    const { migrationCreator, prefilledFieldRows, prefillConfirmed } = useValues(sourceConnectSceneLogic)
    const { setPrefillConfirmed } = useActions(sourceConnectSceneLogic)

    return (
        <MigrationPrefillConfirm
            creator={migrationCreator}
            rows={prefilledFieldRows}
            confirmed={prefillConfirmed}
            onConfirmedChange={setPrefillConfirmed}
            noun="source"
            trustNote="PostHog checks the credentials you enter against this server, so only continue if you trust it."
            newSetupUrl={urls.dataWarehouseSourceConnect(sourceName)}
        />
    )
}

export default SourceConnectScene
