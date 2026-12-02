import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { LemonBanner, LemonSkeleton } from '@posthog/lemon-ui'

import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { getCurrentTeamIdOrNone } from 'lib/utils/getAppContext'
import { sceneAgentPanelLogic } from 'scenes/max/sceneAgentPanelLogic'
import { SceneExport } from 'scenes/sceneTypes'

import { FeaturePreviewSceneGate } from '~/layout/scenes/components/FeaturePreviewSceneGate'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneDivider } from '~/layout/scenes/components/SceneDivider'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { TodayScenePinButton } from '~/layout/today/TodayScenePinButton'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { ProductKey } from '~/queries/schema/schema-general'

import { AccountLogo } from '../../components/Accounts/AccountLogo'
import { customerAnalyticsFeaturePreviewGate } from '../../featurePreviewGate'
import type { AccountApi } from '../../generated/api.schemas'
import { AccountAgentIntegration } from './AccountAgentIntegration'
import { AccountDashboardArea } from './AccountDashboardArea'
import { accountDashboardLogic } from './accountDashboardLogic'
import { AccountDetailActions } from './AccountDetailActions'
import { AccountDetailNavigation } from './AccountDetailNavigation'
import { AccountEngineToggle } from './AccountEngineToggle'
import { AccountPresence } from './AccountPresence'
import { AccountProductActivitySetup } from './AccountProductActivitySetup'
import { AccountSidebar } from './AccountSidebar'
import { AccountStatusTags } from './AccountStatusTags'
import { AccountViewEditorModal } from './AccountViewEditorModal'
import { AccountViewTileEditorModal } from './AccountViewTileEditorModal'
import { ConfigureAccountTabsModal } from './ConfigureAccountTabsModal'
import {
    CustomerAnalyticsAccountSceneLogicProps,
    customerAnalyticsAccountSceneLogic,
} from './customerAnalyticsAccountSceneLogic'
import { parseExternalAccountPath } from './customerAnalyticsAccountSceneUtils'
import { NewAccountViewButton } from './NewAccountViewButton'
import { NewAccountViewDialog } from './NewAccountViewDialog'

export const scene: SceneExport<CustomerAnalyticsAccountSceneLogicProps> = {
    component: CustomerAnalyticsAccountScene,
    logic: customerAnalyticsAccountSceneLogic,
    productKey: ProductKey.CUSTOMER_ANALYTICS,
    paramsToProps: ({ params: { _, accountId } }) => {
        const projectId = getCurrentTeamIdOrNone()
        if (_ !== undefined) {
            const externalRoute = parseExternalAccountPath(router.values.location.pathname)
            return externalRoute
                ? { externalId: externalRoute.externalId, projectId }
                : { invalidRoute: true, projectId }
        }
        return accountId ? { accountId, projectId } : { invalidRoute: true, projectId }
    },
}

function getAccountLogoDomain(account: AccountApi): string | null {
    return account.properties?.website_domain ?? account.properties?.email_domains?.[0] ?? null
}

export function CustomerAnalyticsAccountScene(): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)

    if (!featureFlags[FEATURE_FLAGS.CUSTOMER_ANALYTICS_CSP]) {
        return <NotFound object="page" />
    }

    return (
        <FeaturePreviewSceneGate config={customerAnalyticsFeaturePreviewGate}>
            <CustomerAnalyticsAccountSceneContent />
        </FeaturePreviewSceneGate>
    )
}

function CustomerAnalyticsAccountSceneContent(): JSX.Element {
    const { account, accountLoadError, accountLoading, requestedTab, isAccountMissing } = useValues(
        customerAnalyticsAccountSceneLogic
    )
    const { loadAccount, setActiveTab } = useActions(customerAnalyticsAccountSceneLogic)
    const { sceneIntegrationEnabled } = useValues(sceneAgentPanelLogic)
    const { todayRailEnabled } = useValues(todayShellLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { engine } = useValues(accountDashboardLogic)
    const projectId = getCurrentTeamIdOrNone()
    const showsEngineToggle = !!featureFlags[FEATURE_FLAGS.CUSTOMER_ANALYTICS_ACCOUNT_DASHBOARDS]
    const showsDashboard = showsEngineToggle && engine === 'dashboards-v2'

    if (isAccountMissing) {
        return <NotFound object="account" />
    }

    if (!account && accountLoadError) {
        return (
            <SceneContent className="h-full">
                <LemonBanner
                    type="error"
                    action={{ children: 'Try again', onClick: loadAccount, loading: accountLoading }}
                >
                    Couldn't load this account. Try again.
                </LemonBanner>
            </SceneContent>
        )
    }

    if (!account) {
        return (
            <SceneContent className="h-full">
                <div className="flex flex-1 min-h-0 gap-4">
                    <LemonSkeleton className="h-full w-56" />
                    <LemonSkeleton className="h-32 flex-1" />
                </div>
            </SceneContent>
        )
    }

    return (
        <SceneContent className="h-full min-h-0" data-attr="customer-analytics-account-scene">
            {sceneIntegrationEnabled ? <AccountAgentIntegration account={account} /> : null}
            <SceneTitleSection
                nameAction={<TodayScenePinButton />}
                name={account.name}
                nameSuffix={<AccountStatusTags account={account} />}
                resourceType={{
                    type: 'cohort',
                    forceIcon: <AccountLogo domain={getAccountLogoDomain(account)} name={account.name} />,
                    iconLeadsName: true,
                }}
                actions={
                    <>
                        <AccountPresence />
                        {showsEngineToggle ? <AccountEngineToggle /> : null}
                        {showsDashboard ? (
                            projectId ? (
                                <NewAccountViewButton projectId={projectId} accountId={account.id} />
                            ) : null
                        ) : projectId ? (
                            <AccountDetailActions projectId={projectId} />
                        ) : null}
                    </>
                }
            />
            {projectId ? <AccountProductActivitySetup projectId={projectId} /> : null}
            {/* The rail nav's header already draws a bottom border. */}
            {todayRailEnabled ? null : <SceneDivider className="-mt-4" />}
            {showsDashboard && projectId ? (
                // DashboardView pads itself, so it takes the scene's padding over.
                <main
                    className="flex flex-1 min-h-0 flex-col overflow-y-auto -mx-4 -mt-4"
                    data-attr="account-dashboard"
                >
                    <AccountDashboardArea projectId={projectId} accountId={account.id} requestedTab={requestedTab} />
                </main>
            ) : (
                <div className="@container/account-detail flex flex-1 min-h-0 overflow-y-auto -mt-4 -mr-4 [scrollbar-gutter:stable] @min-[60rem]:-ml-4 @min-[60rem]:[scrollbar-gutter:auto]">
                    <div className="flex min-h-full w-full flex-col gap-4 @min-[60rem]/account-detail:h-full @min-[60rem]/account-detail:min-h-0 @min-[60rem]/account-detail:flex-row">
                        <AccountSidebar account={account} />
                        <main
                            className="flex-1 min-w-0 @min-[60rem]/account-detail:h-full @min-[60rem]/account-detail:min-h-0 @min-[60rem]/account-detail:overflow-y-auto @min-[60rem]/account-detail:[scrollbar-gutter:stable]"
                            data-attr="account-detail-tabs"
                        >
                            {projectId ? (
                                <AccountDetailNavigation
                                    projectId={projectId}
                                    accountId={account.id}
                                    externalId={account.external_id ?? ''}
                                    requestedTab={requestedTab}
                                    onChange={setActiveTab}
                                />
                            ) : null}
                        </main>
                    </div>
                </div>
            )}
            {projectId ? (
                <>
                    <AccountViewEditorModal projectId={projectId} />
                    <ConfigureAccountTabsModal projectId={projectId} />
                    <AccountViewTileEditorModal projectId={projectId} />
                    {showsDashboard ? <NewAccountViewDialog projectId={projectId} accountId={account.id} /> : null}
                </>
            ) : null}
        </SceneContent>
    )
}
