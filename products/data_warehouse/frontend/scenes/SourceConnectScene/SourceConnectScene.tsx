import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import type { ReactNode } from 'react'

import { IconArrowLeft, IconQuestion } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonMarkdown } from 'lib/lemon-ui/LemonMarkdown'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'
import { AuthSceneCard } from 'scenes/authentication/shared/authScene/AuthScene'
import { AuthSceneBackdrop } from 'scenes/authentication/shared/authScene/AuthSceneBackdrop'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SourceFormComponent } from '../../shared/components/forms/SourceForm'
import { MigrationPrefillConfirm } from '../../shared/components/MigrationPrefillConfirm'
import { SourceIcon } from '../../shared/components/SourceIcon'
import { SourceConnectIndex } from './SourceConnectIndex'
import { sourceConnectSceneLogic } from './sourceConnectSceneLogic'

export const scene: SceneExport = {
    component: SourceConnectScene,
    logic: sourceConnectSceneLogic,
}

// Chromeless, like the OAuth consent page, because people arrive from an agent or a terminal to do one thing.
function ConnectLayout({ children }: { children: ReactNode }): JSX.Element {
    return (
        <AuthSceneBackdrop className="h-full overflow-y-auto py-6 px-4">
            <div className="flex flex-col items-center w-full max-w-2xl mx-auto">
                <AuthSceneCard>
                    <div className="flex flex-col gap-4">{children}</div>
                </AuthSceneCard>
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
        migrationPrefillLoading,
        migrationPrefill,
        oauthRedirectUrl,
        submitDisabledReason,
        sourceConnectMethod,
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
    const howToConnect = {
        oauth: `Sign in to ${sourceLabel} to connect it.`,
        credentials: `Enter the connection details for ${sourceLabel}.`,
        both: `Sign in to ${sourceLabel} or enter its connection details.`,
    }[sourceConnectMethod ?? 'credentials']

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
            <div className="flex flex-col items-center gap-4">
                <span className="flex items-center justify-center w-14 h-14 rounded-full border border-[color:var(--auth-scene-note-border)] bg-[var(--auth-scene-note-bg)]">
                    <SourceIcon type={sourceConfig.name} sizePx={36} disableTooltip />
                </span>
                <AuthCardTitle
                    title={`Connect ${sourceLabel}`}
                    sub={
                        storedCredential
                            ? undefined
                            : `${howToConnect} ${
                                  returnToIndex
                                      ? 'PostHog stores the connection encrypted and creates the source when you save.'
                                      : 'Everything you submit is stored encrypted, kept only until the source is created (at most 24 hours), and never shared with anyone, including the assistant that sent you here.'
                              }`
                    }
                    className="w-full"
                />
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
                            oauthRedirectUrl={oauthRedirectUrl}
                        />
                        <LemonButton
                            type="primary"
                            htmlType="submit"
                            loading={isCredentialsFormSubmitting}
                            disabledReason={submitDisabledReason}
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
