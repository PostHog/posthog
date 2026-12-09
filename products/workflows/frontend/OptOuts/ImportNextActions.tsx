import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import type { ImportProviderOptionApi } from 'products/messaging/frontend/generated/api.schemas'

import { providerImportLogic } from './providerImportLogic'

/** The setup step that comes after the import, for a window opened from a setup flow. */
export interface ImportSetupNextStep {
    label: string
    onClick?: () => void
}

export function ImportNextActions({
    provider,
    setupNextStep,
}: {
    provider: ImportProviderOptionApi
    setupNextStep?: ImportSetupNextStep
}): JSX.Element | null {
    const { importNextActions } = useValues(providerImportLogic)
    const { importNextActionClicked } = useActions(providerImportLogic)

    // A setup flow already walks the person through their sending domain.
    const actions = setupNextStep
        ? importNextActions.filter((action) => action.key !== 'add-domain')
        : importNextActions
    if (actions.length === 0 && !setupNextStep) {
        return null
    }
    return (
        <div className="flex flex-wrap gap-2" data-attr={`${provider.key}-import-next-actions`}>
            {actions.map((action, index) => (
                <LemonButton
                    key={action.key}
                    type={index === 0 && !setupNextStep ? 'primary' : 'secondary'}
                    size="small"
                    to={action.to}
                    onClick={() => importNextActionClicked(action.key)}
                    data-attr={`${provider.key}-import-next-action-${action.key}`}
                >
                    {action.label}
                </LemonButton>
            ))}
            {setupNextStep && (
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={() => {
                        importNextActionClicked('setup')
                        setupNextStep.onClick?.()
                    }}
                    data-attr={`${provider.key}-import-next-action-setup`}
                >
                    {setupNextStep.label}
                </LemonButton>
            )}
        </div>
    )
}
