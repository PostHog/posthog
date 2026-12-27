import { OnboardingDataWarehouseSourcesStep } from 'scenes/onboarding/flows/control/data-warehouse/OnboardingDataWarehouseSourcesStep'
import { type ProductOnboardingProvider } from 'scenes/onboarding/flows/control/types'

import { ProductKey } from '~/queries/schema/schema-general'
import { OnboardingStepKey } from '~/types'

export const dataWarehouseOnboarding: ProductOnboardingProvider = {
    steps: (ctx) => [
        {
            id: `${OnboardingStepKey.LINK_DATA}:${ProductKey.DATA_WAREHOUSE}`,
            productKey: ProductKey.DATA_WAREHOUSE,
            stepKey: OnboardingStepKey.LINK_DATA,
            role: ctx.role,
            render: () => <OnboardingDataWarehouseSourcesStep />,
        },
    ],
}
