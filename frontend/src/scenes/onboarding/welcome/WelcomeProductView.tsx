import { useActions, useValues } from 'kea'

import { IconArrowLeft } from '@posthog/icons'
import { LemonButton, LemonCard } from '@posthog/lemon-ui'

import { onboardingWelcomeLogic, WELCOME_PRODUCTS } from './onboardingWelcomeLogic'
import { WelcomeProductNavItem } from './WelcomeProductNavItem'
import { WelcomeProductPanel } from './WelcomeProductPanel'

export function WelcomeProductView(): JSX.Element {
    const { selection } = useValues(onboardingWelcomeLogic)
    const { showSetup, selectProduct } = useActions(onboardingWelcomeLogic)

    return (
        <div className="flex flex-col gap-2">
            <LemonButton
                type="tertiary"
                size="small"
                icon={<IconArrowLeft />}
                className="self-start"
                onClick={() => showSetup()}
                data-attr="onboarding-welcome-back-to-setup"
            >
                Back
            </LemonButton>
            <div className="grid grid-cols-1 gap-4 @min-[56rem]/main-content:grid-cols-[18rem_minmax(0,1fr)]">
                {/* A wrapping row when the columns stack, so the panel stays near the top. */}
                <nav
                    className="flex min-w-0 flex-wrap gap-1 @min-[56rem]/main-content:flex-col @min-[56rem]/main-content:flex-nowrap @min-[56rem]/main-content:gap-px"
                    aria-label="Products"
                >
                    {WELCOME_PRODUCTS.map(({ key, product }) => (
                        <WelcomeProductNavItem
                            key={key}
                            productKey={key}
                            product={product}
                            active={selection === key}
                            onSelect={() => selectProduct(key)}
                        />
                    ))}
                </nav>
                <LemonCard hoverEffect={false} className="min-w-0 p-4">
                    <WelcomeProductPanel />
                </LemonCard>
            </div>
        </div>
    )
}
