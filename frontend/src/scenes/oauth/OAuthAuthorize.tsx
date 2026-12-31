import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { Suspense, useMemo } from 'react'

import { IconCheckCircle, IconLock, IconPlus, IconWarning } from '@posthog/icons'
import { PostHogErrorBoundary } from '@posthog/react'

import { OAuthScopeList } from 'lib/components/ScopeAccessRow/OAuthScopeList'
import { upgradeModalLogic } from 'lib/components/UpgradeModal/upgradeModalLogic'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonCollapse } from 'lib/lemon-ui/LemonCollapse'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { LemonSelect } from 'lib/lemon-ui/LemonSelect'
import { Link } from 'lib/lemon-ui/Link'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { getScopeDescription } from 'lib/scopes'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'
import { InlineCreateForm } from 'scenes/authentication/shared/InlineCreateForm'
import { organizationLogic } from 'scenes/organizationLogic'
import ScopeAccessSelector from 'scenes/settings/user/scopes/ScopeAccessSelector'
import { userLogic } from 'scenes/userLogic'

import { impersonationNoticeLogic } from '~/layout/navigation/ImpersonationNotice/impersonationNoticeLogic'
import { AvailableFeature } from '~/types'

import { SceneExport } from '../sceneTypes'
import { OAuthAuthorizeEmaIssuer } from './OAuthAuthorizeEmaIssuer'
import { OAuthAuthorizeLayout } from './OAuthAuthorizeLayout'
import { oauthAuthorizeLogic } from './oauthAuthorizeLogic'
import { OAuthAuthorizeReauthentication } from './OAuthAuthorizeReauthentication'
import { LazyOAuthConnectSetupStep } from './setupStep/LazyOAuthConnectSetupStep'

export const OAuthAuthorizeError = ({
    title,
    description,
    action,
}: {
    title: string
    description: string
    action?: JSX.Element
}): JSX.Element => {
    return (
        <div className="AuthScene__card flex flex-col items-center gap-4 p-8 text-center">
            <IconWarning className="text-muted-alt text-4xl" />
            <div className="text-xl font-semibold">{title}</div>
            <div className="text-sm text-muted">{description}</div>
            {action}
        </div>
    )
}

export const OAuthAuthorizeSuccess = ({ appName }: { appName: string }): JSX.Element => {
    return (
        <div className="AuthScene__card flex flex-col items-center gap-4 p-8">
            <IconCheckCircle className="text-success text-4xl" />
            <div className="text-xl font-semibold">Authorization successful</div>
            <div className="text-sm text-muted text-center">
                <p>{appName} has been authorized.</p>
                <p className="mt-2">You can close this window.</p>
            </div>
        </div>
    )
}

export const OAuthAuthorizeRedirecting = ({
    appName,
    redirectUrl,
}: {
    appName: string
    redirectUrl: string
}): JSX.Element => {
    return (
        <div className="AuthScene__card flex flex-col items-center gap-4 p-8">
            <Spinner className="text-3xl" />
            <div className="text-xl font-semibold">Redirecting to {appName}…</div>
            <div className="text-sm text-muted text-center max-w-md">
                <p>This usually only takes a moment.</p>
                <p className="mt-2">
                    Not redirected automatically? <Link to={redirectUrl}>Click here</Link>.
                </p>
                <p className="mt-2">
                    If {appName} has already finished authorizing on your end, you can safely close this window.
                </p>
            </div>
        </div>
    )
}

function SetupStepLoadFailed({ appName }: { appName: string }): JSX.Element {
    const { leaveSetupStep } = useActions(oauthAuthorizeLogic)

    useOnMountEffect(() => {
        leaveSetupStep('skip')
    })

    return (
        <OAuthAuthorizeError
            title="The setup options didn't load"
            description={`Continuing to ${appName}.`}
            action={<Spinner />}
        />
    )
}

export const OAuthAuthorize = (): JSX.Element => {
    const {
        scopeGroups,
        alreadyGrantedScopes,
        isStepUp,
        oauthApplication,
        oauthApplicationLoading,
        appName,
        allOrganizations,
        filteredTeams,
        oauthAuthorization,
        isOauthAuthorizationSubmitting,
        isCanceling,
        redirectDomain,
        requiredAccessLevel,
        authorizationComplete,
        isRedirecting,
        redirectUrl,
        scopesWereDefaulted,
        isMcpResource,
        accessControlsApply,
        showCreateProject,
        newProjectLoading,
        newOrganizationLoading,
        selectedOrganization,
        emaIssuerConsent,
        reauthenticationRequired,
        setupStepVisible,
        user,
    } = useValues(oauthAuthorizeLogic)
    const {
        cancel,
        submitOauthAuthorization,
        createNewProject,
        createNewOrganization,
        setShowCreateProject,
        setSelectedOrganization,
        setOauthAuthorizationValue,
        setScopeAccess,
        setScopeGroupAccess,
    } = useActions(oauthAuthorizeLogic)

    const { isReadOnly: isImpersonationReadOnly, isImpersonated } = useValues(impersonationNoticeLogic)
    const { logout } = useActions(userLogic)
    const { guardAvailableFeature } = useValues(upgradeModalLogic)
    const { currentOrganization, currentOrganizationProjectCount, projectCreationForbiddenReason } =
        useValues(organizationLogic)
    // Plan and role data is only loaded for the current organization, so the backend decides for any other one
    const isCurrentOrganizationSelected = selectedOrganization === currentOrganization?.id

    const handleShowCreateProject = (): void => {
        if (!isCurrentOrganizationSelected) {
            setShowCreateProject(true)
            return
        }
        guardAvailableFeature(AvailableFeature.ORGANIZATIONS_PROJECTS, () => setShowCreateProject(true), {
            currentUsage: currentOrganizationProjectCount,
        })
    }

    const orgOptions = useMemo(() => {
        const currentOrgId = user?.organization?.id
        const sorted = [...allOrganizations].sort((a, b) => {
            if (a.id === currentOrgId) {
                return -1
            }
            if (b.id === currentOrgId) {
                return 1
            }
            return a.name.localeCompare(b.name)
        })
        return sorted.map((org) => ({
            value: org.id,
            label: org.name,
        }))
    }, [allOrganizations, user?.organization?.id])

    const projectOptions = useMemo(() => {
        if (!filteredTeams) {
            return []
        }
        const currentTeamId = user?.team?.id
        return [...filteredTeams]
            .sort((a, b) => {
                if (a.id === currentTeamId) {
                    return -1
                }
                if (b.id === currentTeamId) {
                    return 1
                }
                return a.name.localeCompare(b.name)
            })
            .map((team) => ({
                value: team.id,
                label: team.name,
            }))
    }, [filteredTeams, user?.team?.id])

    if (oauthApplicationLoading) {
        return (
            <OAuthAuthorizeLayout>
                <div className="flex items-center justify-center py-12">
                    <Spinner />
                </div>
            </OAuthAuthorizeLayout>
        )
    }

    if (!oauthApplication) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeError
                    title="No application found"
                    description="The application requesting access to your data does not exist."
                />
            </OAuthAuthorizeLayout>
        )
    }

    if (reauthenticationRequired) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeReauthentication />
            </OAuthAuthorizeLayout>
        )
    }

    if (authorizationComplete) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeSuccess appName={appName} />
            </OAuthAuthorizeLayout>
        )
    }

    if (isRedirecting) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeRedirecting appName={appName} redirectUrl={redirectUrl} />
            </OAuthAuthorizeLayout>
        )
    }

    if (setupStepVisible) {
        return (
            <OAuthAuthorizeLayout>
                {/* Not ChunkLoadErrorBoundary: its page reload would drop the person back on the consent form,
                    and a chunk that keeps failing would then never let them finish connecting. */}
                <PostHogErrorBoundary fallback={<SetupStepLoadFailed appName={appName} />}>
                    <Suspense
                        fallback={
                            <div className="flex items-center justify-center py-12">
                                <Spinner />
                            </div>
                        }
                    >
                        <LazyOAuthConnectSetupStep.Component />
                    </Suspense>
                </PostHogErrorBoundary>
            </OAuthAuthorizeLayout>
        )
    }

    if (emaIssuerConsent) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeEmaIssuer consent={emaIssuerConsent} />
            </OAuthAuthorizeLayout>
        )
    }

    if (user && allOrganizations.length === 0) {
        return (
            <OAuthAuthorizeLayout>
                <OAuthAuthorizeError
                    title="Create an organization to continue"
                    description={`${appName} needs access to a PostHog organization, and your account doesn't belong to one yet. Create one here and PostHog adds a project to it. If your team already uses PostHog, ask an admin to invite you instead.`}
                    action={
                        <div className="w-full flex flex-col items-center gap-2">
                            <div className="w-full text-left" data-attr="oauth-authorize-create-organization">
                                <InlineCreateForm
                                    label="Organization name"
                                    placeholder="e.g. Acme"
                                    loading={newOrganizationLoading}
                                    onSubmit={createNewOrganization}
                                />
                            </div>
                            <LemonButton
                                type="tertiary"
                                size="small"
                                onClick={cancel}
                                loading={isCanceling}
                                disabledReason={newOrganizationLoading ? 'Creating the organization' : undefined}
                                data-attr="oauth-authorize-no-organization-cancel"
                            >
                                Cancel and return to {appName}
                            </LemonButton>
                        </div>
                    }
                />
            </OAuthAuthorizeLayout>
        )
    }

    return (
        <OAuthAuthorizeLayout>
            <div className="shrink-0 mb-3">
                <AuthCardTitle
                    title={
                        <>
                            <span>{isStepUp ? 'Grant additional access to ' : 'Authorize '}</span>
                            <span>{appName}</span>
                        </>
                    }
                    sub={
                        isStepUp ? (
                            <>
                                <span>{`${appName} is requesting additional permissions.`}</span>
                                <br />
                                <span>Your previously granted access stays the same.</span>
                            </>
                        ) : (
                            `${appName} is requesting access to your data.`
                        )
                    }
                    className="mb-2"
                />
                {user && (
                    <div className="flex items-center justify-center gap-1.5 min-w-0 text-sm text-muted">
                        <ProfilePicture user={user} size="sm" className="shrink-0" />
                        <span className="truncate">
                            <span className="font-semibold text-primary">{user.email}</span>
                            {[currentOrganization?.name ?? user.organization?.name, window.location.host]
                                .filter(Boolean)
                                .map((part) => ` · ${part}`)
                                .join('')}
                        </span>
                        <LemonButton
                            type="tertiary"
                            size="small"
                            className="shrink-0"
                            onClick={() => logout(true)}
                            data-attr="oauth-authorize-not-you"
                        >
                            Not you? Log out
                        </LemonButton>
                    </div>
                )}
            </div>

            {/* Nothing in the column grows: the card hugs a short permission list, and only
                stretches to the window height when the list is longer than that. */}
            <Form logic={oauthAuthorizeLogic} formKey="oauthAuthorization" className="flex flex-col min-h-0">
                <div className="AuthScene__card flex flex-col min-h-0 overflow-hidden">
                    {/* Everything the person reads and adjusts scrolls in here. The action row
                        below sits outside, so Authorize stays reachable however many
                        permissions the application asks for. */}
                    {/* The scrollbar gutter is always reserved. When a group opens and the scrollbar
                        appears, the column does not move. */}
                    <div
                        className="flex flex-col min-h-0 overflow-y-auto [scrollbar-gutter:stable]"
                        data-attr="oauth-permissions-scroll"
                    >
                        <div className="flex flex-col gap-4 sm:gap-6 p-4 sm:p-6">
                            {isImpersonated && (
                                <div className="flex items-center gap-2 p-3 bg-danger-highlight border border-danger rounded text-sm">
                                    <IconWarning className="text-warning shrink-0" />
                                    <span>
                                        <strong>You are impersonating someone.</strong> Any OAuth tokens authorized in
                                        this session are short-lived and will be revoked when impersonation ends
                                        {isImpersonationReadOnly
                                            ? ', and write scopes will be downgraded to read-only'
                                            : ''}
                                        .
                                    </span>
                                </div>
                            )}

                            {!oauthApplication.is_verified && (
                                <div className="flex items-center gap-2 p-3 bg-warning-highlight border border-warning rounded text-sm">
                                    <IconWarning className="text-warning shrink-0" />
                                    <span>
                                        <strong>Unverified application.</strong> This application has not been verified
                                        by PostHog. Only continue if you recognize and trust this application.
                                    </span>
                                </div>
                            )}

                            {scopesWereDefaulted && (
                                <LemonBanner type="info">
                                    <strong>No permissions requested.</strong>{' '}
                                    {isMcpResource
                                        ? "This application didn't request specific permissions. Showing all permissions the PostHog MCP server supports."
                                        : "This application didn't request specific permissions, so everything it can access is selected below. Change anything you don't want to grant."}
                                </LemonBanner>
                            )}

                            {requiredAccessLevel === 'team' ? (
                                <>
                                    <div className="flex flex-col gap-2">
                                        <LemonLabel>Organization</LemonLabel>
                                        <LemonSelect
                                            fullWidth
                                            placeholder="Select organization"
                                            options={orgOptions}
                                            value={selectedOrganization}
                                            onChange={(val) => {
                                                if (val) {
                                                    setSelectedOrganization(val)
                                                }
                                            }}
                                        />
                                    </div>

                                    <div className="flex flex-col gap-2">
                                        <LemonLabel>Project</LemonLabel>
                                        {showCreateProject ? (
                                            <InlineCreateForm
                                                label="New project name"
                                                placeholder="e.g. My App"
                                                loading={newProjectLoading}
                                                onSubmit={createNewProject}
                                                onCancel={() => setShowCreateProject(false)}
                                            />
                                        ) : (
                                            <div className="flex items-center gap-2">
                                                <div className="flex-1 min-w-0">
                                                    <LemonSelect
                                                        fullWidth
                                                        placeholder={
                                                            selectedOrganization
                                                                ? 'Select project'
                                                                : 'Select an organization first'
                                                        }
                                                        options={projectOptions}
                                                        value={oauthAuthorization.scoped_teams[0] ?? null}
                                                        onChange={(val) => {
                                                            if (val) {
                                                                setOauthAuthorizationValue('scoped_teams', [val])
                                                            }
                                                        }}
                                                        disabledReason={
                                                            !selectedOrganization
                                                                ? 'Select an organization first'
                                                                : undefined
                                                        }
                                                    />
                                                </div>
                                                <LemonButton
                                                    className="shrink-0"
                                                    type="secondary"
                                                    size="small"
                                                    icon={<IconPlus />}
                                                    disabledReason={
                                                        !selectedOrganization
                                                            ? 'Select an organization first'
                                                            : isCurrentOrganizationSelected
                                                              ? (projectCreationForbiddenReason ?? undefined)
                                                              : undefined
                                                    }
                                                    onClick={handleShowCreateProject}
                                                />
                                            </div>
                                        )}
                                    </div>
                                </>
                            ) : (
                                <ScopeAccessSelector
                                    accessType={oauthAuthorization.access_type}
                                    organizations={allOrganizations}
                                    teams={filteredTeams ?? undefined}
                                    requiredAccessLevel={requiredAccessLevel}
                                    autoSelectFirst={true}
                                />
                            )}
                        </div>

                        <div className="flex flex-col">
                            <OAuthScopeList
                                title={isStepUp ? 'Additional permissions' : 'Permissions'}
                                groups={scopeGroups}
                                onChangeRow={setScopeAccess}
                                onChangeGroup={setScopeGroupAccess}
                                dataAttrPrefix="oauth-scope-group"
                                // Sticky and full-bleed, so the list-wide controls stay in reach once the
                                // first rows scroll away. z-10 clears the access selectors, whose own
                                // parts sit at z-index 2.
                                headerClassName="AuthScene__cardSurface sticky top-0 z-10 px-4 sm:px-6 py-2 border-y border-border"
                                bodyClassName="px-4 sm:px-6 pt-3 pb-4"
                            />
                            {alreadyGrantedScopes.length > 0 && (
                                <div className="px-4 sm:px-6 pb-4">
                                    <LemonCollapse
                                        key={alreadyGrantedScopes.join(' ')}
                                        embedded
                                        size="small"
                                        panels={[
                                            {
                                                key: 'granted-scopes',
                                                header: 'Show previously granted scopes',
                                                dataAttr: 'oauth-show-granted-scopes',
                                                content: (
                                                    <ul className="list-disc pl-5 mb-0 text-sm">
                                                        {alreadyGrantedScopes.map((scope) => {
                                                            const description = getScopeDescription(scope)
                                                            return description ? (
                                                                <li key={scope}>{description}</li>
                                                            ) : null
                                                        })}
                                                    </ul>
                                                ),
                                            },
                                        ]}
                                    />
                                </div>
                            )}
                            {accessControlsApply && (
                                <div className="px-4 sm:px-6 pb-4">
                                    <LemonBanner type="info" icon={<IconLock className="LemonBanner__icon" />}>
                                        <strong className="block">Access controls still apply.</strong>
                                        {appName} can only do what both your access level and these permissions allow.
                                    </LemonBanner>
                                </div>
                            )}
                        </div>
                    </div>

                    <div className="shrink-0 flex flex-col gap-3 px-4 sm:px-6 py-4 border-t border-border">
                        {redirectDomain && (
                            <div className="text-xs text-muted">
                                <p>
                                    Once you authorize, you will be redirected to <strong>{redirectDomain}</strong>
                                </p>
                                <p>
                                    The developer of {appName}'s privacy policy and terms of service apply to this
                                    application
                                </p>
                            </div>
                        )}

                        <div className="flex flex-col-reverse sm:flex-row sm:justify-end gap-2">
                            <LemonButton
                                type="tertiary"
                                status="alt"
                                htmlType="button"
                                data-attr="oauth-authorize-cancel"
                                loading={isCanceling}
                                disabledReason={
                                    isCanceling
                                        ? 'Canceling...'
                                        : isOauthAuthorizationSubmitting
                                          ? 'Processing...'
                                          : undefined
                                }
                                onClick={(e) => {
                                    e.preventDefault()
                                    cancel()
                                }}
                            >
                                Cancel
                            </LemonButton>
                            <LemonButton
                                type="primary"
                                htmlType="submit"
                                data-attr="oauth-authorize-submit"
                                loading={isOauthAuthorizationSubmitting}
                                disabledReason={
                                    isOauthAuthorizationSubmitting
                                        ? 'Authorizing...'
                                        : isCanceling
                                          ? 'Processing...'
                                          : undefined
                                }
                                onClick={() => submitOauthAuthorization()}
                            >
                                <span>{isStepUp ? 'Grant additional access' : `Authorize ${appName}`}</span>
                            </LemonButton>
                        </div>
                    </div>
                </div>
            </Form>
        </OAuthAuthorizeLayout>
    )
}

export const scene: SceneExport = {
    component: OAuthAuthorize,
    logic: oauthAuthorizeLogic,
}
