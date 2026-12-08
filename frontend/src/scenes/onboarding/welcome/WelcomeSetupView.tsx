import { useActions, useValues } from 'kea'

import { IconChevronDown } from '@posthog/icons'
import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { getProductIcon, toSentenceCase } from 'lib/onboarding/utils'

import { onboardingWelcomeLogic, WELCOME_PRODUCTS } from './onboardingWelcomeLogic'
import { WelcomeAskCard } from './WelcomeAskCard'
import { WelcomeInstallCard } from './WelcomeInstallCard'
import { WelcomeLoading } from './WelcomeLoading'
import { WelcomeSetupSteps } from './WelcomeSetupSteps'

export function WelcomeSetupView(): JSX.Element {
    const { connectedApp, connectedAppLoading } = useValues(onboardingWelcomeLogic)
    const { selectProduct } = useActions(onboardingWelcomeLogic)

    if (connectedAppLoading) {
        return <WelcomeLoading />
    }

    return (
        <div className="flex flex-col gap-4" data-attr="onboarding-welcome-setup">
            <WelcomeSetupSteps />
            {connectedApp ? (
                <div className="grid grid-cols-1 gap-4 @min-[56rem]/main-content:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                    <WelcomeInstallCard />
                    <WelcomeAskCard appName={connectedApp.name} />
                </div>
            ) : (
                <div className="max-w-3xl">
                    <WelcomeInstallCard />
                </div>
            )}
            <div className="flex flex-wrap items-center gap-2 text-sm text-secondary">
                <span>Want to set up one product on its own, like session replay or error tracking?</span>
                <LemonMenu
                    items={WELCOME_PRODUCTS.map(({ key, product }) => ({
                        label: toSentenceCase(product.name),
                        icon: getProductIcon(product.icon, { iconColor: product.iconColor }),
                        onClick: () => selectProduct(key),
                        'data-attr': `onboarding-welcome-product-${key}`,
                    }))}
                    placement="bottom-start"
                >
                    <LemonButton
                        type="secondary"
                        size="small"
                        sideIcon={<IconChevronDown />}
                        data-attr="onboarding-welcome-product-menu"
                    >
                        Set up a product
                    </LemonButton>
                </LemonMenu>
            </div>
        </div>
    )
}
