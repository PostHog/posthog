import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconChevronDown, IconGithub } from '@posthog/icons'
import { LemonBanner, LemonButton, Link } from '@posthog/lemon-ui'

import api from 'lib/api'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { GitHubInstallRequestsBanner } from 'lib/integrations/GitHubInstallRequestsBanner'
import { githubInstallRequestsLogic } from 'lib/integrations/githubInstallRequestsLogic'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import type { IntegrationConnectSurface, IntegrationLinkExistingCounts } from 'lib/integrations/utils'
import { LemonMenu } from 'lib/lemon-ui/LemonMenu'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { cn } from 'lib/utils/css-classes'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import type { GitHubAvailableInstallationApi } from 'products/integrations/frontend/generated/api.schemas'

import { accountLabel, sourceLabel } from './githubInstallationLabels'
import { Integration, useIntegrations } from './Integration'
import { QuillGithubIntegration } from './QuillGithubIntegration'

export function GithubIntegration({
    next,
    centered = false,
    connectSurface,
    connectText = 'Connect account',
    emphasizeConnect = false,
    showPersonalConnectionHelp = true,
    showManageButton = true,
    connectDescription,
    integrationSuffix,
    onAuthorize,
    authorizing = false,
}: {
    next?: string
    onAuthorize?: (url: string) => void
    authorizing?: boolean
    centered?: boolean
    connectText?: string
    emphasizeConnect?: boolean
    showPersonalConnectionHelp?: boolean
    showManageButton?: boolean
    connectDescription?: React.ReactNode
    integrationSuffix?: JSX.Element
    /**
     * Where this card is rendered, reported as the `surface` on `integration_connect_clicked`.
     * Omit it only on the OAuth landing page, which reports every kind's connect click itself —
     * passing it there would count one click twice. Every other render site should set it.
     */
    connectSurface?: IntegrationConnectSurface
}): JSX.Element {
    const [visibleDiscoveryId, setVisibleDiscoveryId] = useState<string | null>(null)
    const { currentTeam } = useValues(teamLogic)
    const {
        linkedGithubInstallationLoading,
        githubAvailableInstallations,
        githubPersonalConnected,
        githubAvailableInstallationsResponse,
        githubAvailableInstallationsResponseLoading,
        githubDiscoveryFailed,
    } = useValues(integrationsLogic)
    const {
        linkExistingGithubInstallation,
        loadGithubAvailableInstallations,
        findExistingGithubInstallation,
        startPolling,
        stopPolling,
        subscribeGithubSuggestions,
        unsubscribeGithubSuggestions,
    } = useActions(integrationsLogic)
    const { reportIntegrationConnectClicked, reportIntegrationLinkExistingOffered, reportGithubInstallationSelected } =
        useActions(eventUsageLogic)
    const { hasPendingInstallRequests } = useValues(githubInstallRequestsLogic)
    const githubIntegrations = useIntegrations('github')
    const quillSurface = useQuillSurface()

    // integrationsLogic is a singleton mounted from dozens of unrelated surfaces, so this fetch
    // hangs off the GitHub setup UI instead of the shared integrations load. Polling is likewise
    // scoped to the settings surface: an uninstall on GitHub should show up while someone is looking.
    useOnMountEffect(() => {
        startPolling()
        subscribeGithubSuggestions()
        return () => {
            unsubscribeGithubSuggestions()
            stopPolling()
        }
    })

    const settingsPath = next ?? urls.settings('environment-integrations')
    const authorizationUrl = api.integrations.authorizeUrl({
        next: currentTeam?.id ? urls.project(currentTeam.id, settingsPath) : settingsPath,
        kind: 'github',
    })

    const installations = githubAvailableInstallations ?? []
    const isConnected = githubIntegrations.length > 0
    const canLinkExisting = !isConnected && installations.length > 0
    const multipleInstallations = installations.length > 1
    const pickerOpen =
        visibleDiscoveryId !== null && visibleDiscoveryId === githubAvailableInstallationsResponse?.discovery_id
    const installRequestInProgress = hasPendingInstallRequests
    const lookingForInstallations =
        !isConnected && !githubAvailableInstallationsResponse && githubAvailableInstallationsResponseLoading
    const personalDiscoveryFailed =
        !isConnected &&
        !githubAvailableInstallationsResponseLoading &&
        (githubDiscoveryFailed || githubAvailableInstallationsResponse?.personal_discovery_status === 'unavailable')
    const hideConnect = installRequestInProgress || (isConnected && !showManageButton)
    const showPersonalHelp =
        showPersonalConnectionHelp && !isConnected && installations.length === 0 && githubPersonalConnected === false

    // A discovery response is reported only after its suggestions render.
    const offeredInstallationIds =
        canLinkExisting && (!multipleInstallations || pickerOpen)
            ? installations.map((installation) => installation.installation_id).join(',')
            : ''
    useEffect(() => {
        if (offeredInstallationIds) {
            reportIntegrationLinkExistingOffered('github', connectSurface ?? 'integration_landing_page', {
                ...countInstallations(installations),
                discoveryId: githubAvailableInstallationsResponse?.discovery_id,
                installationIds: installations.map((installation) => installation.installation_id),
                responseAgeMs: Math.max(
                    0,
                    Date.now() - Date.parse(githubAvailableInstallationsResponse?.discovered_at ?? '')
                ),
            })
        }
    }, [offeredInstallationIds, connectSurface, githubAvailableInstallationsResponse?.discovery_id]) // oxlint-disable-line react-hooks/exhaustive-deps

    // Silent without `connectSurface`, because the only card rendered without one sits on the OAuth
    // landing page, which already reports every kind's connect click for itself.
    const reportConnect = (variant?: IntegrationConnectSurface): void => {
        if (connectSurface) {
            reportIntegrationConnectClicked('github', 'github', variant ?? connectSurface)
        }
    }

    const finishConnecting = (): void => {
        reportConnect('install_approved_banner')
        onAuthorize?.(authorizationUrl)
    }

    const setPickerVisible = (visible: boolean): void =>
        setVisibleDiscoveryId(visible ? (githubAvailableInstallationsResponse?.discovery_id ?? null) : null)

    const linkInstallation = (installationId?: string): void => {
        // Reusing an existing install never leaves PostHog, so it's a
        // connect that skips GitHub entirely — worth separating from the
        // clicks that redirect out. Falls back to `connectSurface` like
        // every other button here, instead of a fixed literal, so the
        // surface still says where the click happened.
        reportConnect(connectSurface === 'settings' ? 'settings_link_existing' : undefined)
        reportGithubInstallationSelected(
            connectSurface ?? 'integration_landing_page',
            githubAvailableInstallationsResponse?.discovery_id,
            installationId,
            Math.max(0, Date.now() - Date.parse(githubAvailableInstallationsResponse?.discovered_at ?? ''))
        )
        linkExistingGithubInstallation(installationId)
    }

    const connect = (): void => {
        reportConnect()
        onAuthorize?.(authorizationUrl)
    }

    const findExisting = (): void => {
        reportConnect(connectSurface === 'settings' ? 'settings_find_existing' : undefined)
        findExistingGithubInstallation()
    }

    const connectOrManage = (): void => {
        reportConnect(isConnected ? 'settings_manage' : undefined)
        onAuthorize?.(authorizationUrl)
    }

    if (quillSurface) {
        return (
            <QuillGithubIntegration
                centered={centered}
                integrationSuffix={integrationSuffix}
                authorizationUrl={onAuthorize ? undefined : authorizationUrl}
                authorizing={authorizing}
                emphasizeConnect={emphasizeConnect}
                connectText={connectText}
                connectDescription={connectDescription}
                isConnected={isConnected}
                canLinkExisting={canLinkExisting}
                installations={installations}
                personalGithubLogin={githubAvailableInstallationsResponse?.personal_github_login}
                linkingInstallation={linkedGithubInstallationLoading}
                projectName={currentTeam?.name}
                lookingForInstallations={lookingForInstallations}
                personalDiscoveryFailed={personalDiscoveryFailed}
                hideConnect={hideConnect}
                showManageHint={isConnected && showManageButton}
                showPersonalHelp={showPersonalHelp}
                onFinishConnecting={finishConnecting}
                onPickerVisibilityChange={setPickerVisible}
                onLinkInstallation={linkInstallation}
                onRetryDiscovery={loadGithubAvailableInstallations}
                onFindExisting={findExisting}
                onConnect={connect}
                onConnectOrManage={connectOrManage}
            />
        )
    }

    return (
        <Integration kind="github" centered={centered} integrationSuffix={integrationSuffix}>
            {/* w-full because Integration drops its children into a bare flex row, which would
                otherwise size the banner to its longest word. */}
            <div className="flex flex-col gap-y-4 w-full">
                <GitHubInstallRequestsBanner
                    finishConnectingUrl={onAuthorize ? undefined : authorizationUrl}
                    connecting={authorizing}
                    onFinishConnecting={finishConnecting}
                    variant={emphasizeConnect ? 'onboarding' : 'default'}
                />
                {/* An install GitHub already has is the exception, not a second way to connect, so it
                    reads as an aside with its own action rather than a button competing with the one
                    below. */}
                {canLinkExisting && (
                    <LemonBanner type="info" hideIcon>
                        {/* Wraps because the centered cards (onboarding, the integration landing page)
                            are narrow enough that the sentence and the button can't share a row. */}
                        <div className="flex flex-wrap items-center gap-3">
                            <span className="min-w-0 text-sm font-normal">
                                {multipleInstallations ? (
                                    <>PostHog is already installed on more than one GitHub account.</>
                                ) : (
                                    <>
                                        {installations[0].source_team_id !== null ? (
                                            <span>
                                                PostHog is installed on{' '}
                                                <strong>{accountLabel(installations[0])}</strong> and connected to{' '}
                                                <strong>
                                                    {installations[0].source_team_name ??
                                                        `project ${installations[0].source_team_id}`}
                                                </strong>
                                                .
                                            </span>
                                        ) : (
                                            <span>
                                                PostHog is installed on the GitHub account{' '}
                                                <strong>{accountLabel(installations[0])}</strong>.{' '}
                                                <span>
                                                    {sourceLabel(
                                                        installations[0],
                                                        githubAvailableInstallationsResponse?.personal_github_login
                                                    )}
                                                    .
                                                </span>
                                            </span>
                                        )}
                                    </>
                                )}
                            </span>
                            <GitHubInstallationLink
                                onVisibilityChange={setPickerVisible}
                                personalGithubLogin={githubAvailableInstallationsResponse?.personal_github_login}
                                installations={installations}
                                loading={linkedGithubInstallationLoading}
                                emphasizeInstallation={emphasizeConnect}
                                onLink={linkInstallation}
                                projectName={currentTeam?.name}
                            />
                        </div>
                        {installations.some((installation) => installation.source_team_id === null) && (
                            <p className="mb-0 mt-2 text-sm font-normal">
                                GitHub can include accounts whose repositories you can access.
                            </p>
                        )}
                    </LemonBanner>
                )}
                {lookingForInstallations && (
                    <span role="status" className="sr-only">
                        Looking for existing GitHub installations…
                    </span>
                )}
                {personalDiscoveryFailed && (
                    <LemonBanner type="warning">
                        <div className="flex flex-wrap items-center gap-2">
                            <span>Couldn't check your personal GitHub connection.</span>
                            <LemonButton size="small" onClick={loadGithubAvailableInstallations}>
                                Retry
                            </LemonButton>
                        </div>
                    </LemonBanner>
                )}
                {hideConnect ? null : emphasizeConnect && !isConnected ? (
                    <div className={cn('flex w-full flex-col gap-4', centered ? 'items-center' : 'items-start')}>
                        <div className={cn('flex flex-wrap gap-2', centered && 'justify-center')}>
                            <LemonButton
                                type={canLinkExisting ? 'secondary' : 'primary'}
                                icon={<IconGithub />}
                                disableClientSideRouting
                                to={onAuthorize ? undefined : authorizationUrl}
                                loading={authorizing}
                                onClick={connect}
                            >
                                {canLinkExisting ? 'Connect a different organization or repository' : connectText}
                            </LemonButton>
                        </div>
                        {connectDescription !== '' && (
                            <p className="m-0 max-w-[520px] text-center text-[13px] text-tertiary">
                                {connectDescription ?? (
                                    <>
                                        PostHog uses GitHub to create reports and pull requests based on your code.
                                        After connecting GitHub, you can run Wizard in the background to complete setup.
                                    </>
                                )}
                            </p>
                        )}
                    </div>
                ) : (
                    <div className={cn('flex flex-wrap gap-2', centered && 'justify-center')}>
                        {/* This leaves PostHog entirely, and a GitHub App installs at most once per
                            account, so GitHub offers install where it's missing and configure where it
                            isn't. "Connect account" matches the Linear and Jira cards, which name the
                            third party's container. */}
                        <LemonButton
                            type="secondary"
                            disableClientSideRouting
                            to={onAuthorize ? undefined : authorizationUrl}
                            loading={authorizing}
                            onClick={connectOrManage}
                        >
                            {isConnected ? 'Manage on GitHub' : connectText}
                        </LemonButton>
                    </div>
                )}
                {isConnected && showManageButton && (
                    <p className={cn('text-secondary text-xs mb-0', centered && 'text-center')}>
                        Add the PostHog app to another GitHub account, or change which repositories it can see.
                    </p>
                )}
                {showPersonalHelp && (
                    <p className={cn('text-secondary text-xs mb-0', centered && 'text-center')}>
                        <span>Already installed the PostHog GitHub App but don't see it here?</span>{' '}
                        <Link onClick={findExisting} data-attr="github-find-existing-installation">
                            Find your installation
                        </Link>
                    </p>
                )}
            </div>
        </Integration>
    )
}

function countInstallations(installations: GitHubAvailableInstallationApi[]): IntegrationLinkExistingCounts {
    return {
        total: installations.length,
        sibling: installations.filter((installation) => installation.source_team_id !== null).length,
        orphan: installations.filter((installation) => installation.source_team_id === null).length,
        unnamed: installations.filter((installation) => !installation.account_name).length,
    }
}

export function GitHubInstallationLink({
    installations,
    loading,
    onLink,
    projectName,
    emphasizeInstallation = false,
    personalGithubLogin,
    onVisibilityChange,
}: {
    installations: GitHubAvailableInstallationApi[]
    personalGithubLogin?: string | null
    onVisibilityChange?: (visible: boolean) => void
    loading: boolean
    onLink: (installationId?: string) => void
    /** Named on the button, so it's clear which project the install lands in. */
    projectName?: string
    emphasizeInstallation?: boolean
}): JSX.Element | null {
    if (installations.length === 0) {
        return null
    }

    if (installations.length === 1) {
        // Always name the installation, even when there's only one to pick. Omitting it asks the
        // backend to auto-resolve from a sibling project, which an orphan installation has none of.
        return (
            <LemonButton
                type={emphasizeInstallation ? 'primary' : 'secondary'}
                size="small"
                loading={loading}
                onClick={() => onLink(installations[0].installation_id)}
            >
                {emphasizeInstallation
                    ? `Connect ${accountLabel(installations[0])}`
                    : `Connect to ${projectName ?? 'this project'}`}
            </LemonButton>
        )
    }

    return (
        <LemonMenu
            onVisibilityChange={onVisibilityChange}
            items={installations.map((installation) => ({
                key: installation.installation_id,
                label: (
                    <span className="flex flex-col items-start">
                        <span>{accountLabel(installation)}</span>
                        <span className="text-xs text-secondary">{sourceLabel(installation, personalGithubLogin)}</span>
                    </span>
                ),
                disabledReason: loading ? 'Connecting an account' : undefined,
                onClick: () => onLink(installation.installation_id),
            }))}
        >
            <LemonButton
                type={emphasizeInstallation ? 'primary' : 'secondary'}
                size="small"
                loading={loading}
                sideIcon={<IconChevronDown />}
            >
                {emphasizeInstallation ? 'Choose an existing installation' : 'Choose an account'}
            </LemonButton>
        </LemonMenu>
    )
}
