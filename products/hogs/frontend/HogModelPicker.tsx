import { useActions, useAsyncActions, useValues } from 'kea'
import { useId } from 'react'

import { CodexConnectModal } from 'scenes/settings/user/CodexConnectModal'
import { personalCodexIntegrationLogic } from 'scenes/settings/user/personalCodexIntegrationLogic'

import { CodexIntegrationStatusEnumApi } from '~/generated/core/api.schemas'

import { ComposerBillingIndicator } from 'products/posthog_ai/frontend/api/primitives'
import { ModelAccessEnumApi, RuntimeAdapterEnumApi } from 'products/tasks/frontend/generated/api.schemas'

import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { hogModelsLogic } from './hogModelsLogic'

export function HogModelPicker({
    project,
    hog,
    perform,
}: {
    project: number
    hog: string
    perform: (action: () => Promise<void>) => Promise<void>
}): JSX.Element {
    const modelsLogic = hogModelsLogic({ project, hog })
    const { models: choices, modelsError } = useValues(modelsLogic)
    const { loadHogModels } = useActions(modelsLogic)
    const { chooseHogModel } = useAsyncActions(modelsLogic)
    const { codexIntegration } = useValues(personalCodexIntegrationLogic)
    const { openConnectModal } = useActions(personalCodexIntegrationLogic)
    const opener = `hogs:${useId()}`
    const value = { model: choices?.selected ?? null, effort: choices?.effort ?? null }
    const resolved = useResolvedHogModel(choices?.models, value)
    const billing = choices?.billing ?? ModelAccessEnumApi.PosthogGateway
    const isCodex = (model: string | null): boolean =>
        choices?.models.find((option) => option.model === model)?.runtime_adapter === RuntimeAdapterEnumApi.Codex
    const ownPlan = billing === ModelAccessEnumApi.OwnSubscription

    const save = (next: HogModelSelection & { billing: ModelAccessEnumApi }): void =>
        void perform(async () => {
            await chooseHogModel(next)
        })

    return (
        <>
            {ownPlan && isCodex(resolved.model) && <ComposerBillingIndicator ownPlan />}
            <HogModelChoice
                models={choices?.models}
                error={modelsError ?? undefined}
                onRetry={loadHogModels}
                value={value}
                onChange={(next) =>
                    save({
                        ...next,
                        billing:
                            next.model === resolved.model || isCodex(next.model)
                                ? billing
                                : ModelAccessEnumApi.PosthogGateway,
                    })
                }
                codexBilling={{
                    value: billing,
                    planConnected: codexIntegration?.status === CodexIntegrationStatusEnumApi.Connected,
                    onChange: (nextBilling) =>
                        save({ model: resolved.model, effort: resolved.effort, billing: nextBilling }),
                    onConnectPlan: () => openConnectModal(opener),
                }}
            />
            <CodexConnectModal opener={opener} />
        </>
    )
}
