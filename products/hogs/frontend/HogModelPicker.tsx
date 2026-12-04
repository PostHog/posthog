import { useActions, useValues } from 'kea'
import { useCallback, useId } from 'react'

import api from 'lib/api'
import { CodexConnectModal } from 'scenes/settings/user/CodexConnectModal'
import { personalCodexIntegrationLogic } from 'scenes/settings/user/personalCodexIntegrationLogic'

import { CodexIntegrationStatusEnumApi } from '~/generated/core/api.schemas'

import {
    DEFAULT_COMPOSER_MODEL,
    resolveEffortForModel,
    taskRunDefaultsLogic,
} from 'products/posthog_ai/frontend/api/logics'
import { ComposerBillingIndicator, ComposerModelEffortPickers } from 'products/posthog_ai/frontend/api/primitives'
import {
    ModelAccessEnumApi,
    type ModelChoiceApi,
    type ReasoningEffortEnumApi,
    RuntimeAdapterEnumApi,
} from 'products/tasks/frontend/generated/api.schemas'

import { replicaUrl } from './replica'
import { useHogsResource } from './useHogsResource'

interface HogChatModels {
    models: ModelChoiceApi[]
    selected: string | null
    effort: string | null
    billing: ModelAccessEnumApi
}

interface HogChatModelChoice {
    model: string | null
    effort: string | null
    billing: ModelAccessEnumApi
}

export function HogModelPicker({
    project,
    hog,
    perform,
}: {
    project: number
    hog: string
    perform: (action: () => Promise<void>) => Promise<void>
}): JSX.Element | null {
    const url = `${replicaUrl(project)}/topics/${hog}/models/`
    const resource = useHogsResource(
        useCallback((signal: AbortSignal) => api.get<HogChatModels>(url, { signal }), [url])
    )
    const { defaultModel, defaultEffort, myConfigLoading } = useValues(taskRunDefaultsLogic)
    const { codexIntegration } = useValues(personalCodexIntegrationLogic)
    const { openConnectModal } = useActions(personalCodexIntegrationLogic)
    const opener = `hogs:${useId()}`
    const choices = resource.value

    if (!choices) {
        return null
    }
    const models = choices.models
    const fallback = models.find((option) => option.model === (defaultModel ?? DEFAULT_COMPOSER_MODEL))?.model
    const selectedModel = choices.selected ?? fallback ?? models[0]?.model ?? DEFAULT_COMPOSER_MODEL
    const selectedEffort = resolveEffortForModel(models, choices.effort ?? defaultEffort, selectedModel)
    const isCodex = (model: string): boolean =>
        models.find((option) => option.model === model)?.runtime_adapter === RuntimeAdapterEnumApi.Codex
    const ownPlan = choices.billing === ModelAccessEnumApi.OwnSubscription

    const save = (next: HogChatModelChoice): void =>
        void perform(async () => {
            await api.put(url, next)
            resource.retry()
        })

    return (
        <>
            {ownPlan && isCodex(selectedModel) && <ComposerBillingIndicator ownPlan />}
            <ComposerModelEffortPickers
                models={models}
                selectedModel={selectedModel}
                defaultModel={defaultModel}
                isDefaultModelLoading={myConfigLoading}
                isDefaultSelection={!choices.selected}
                selectedEffort={selectedEffort}
                onModelChange={(model) =>
                    save({
                        model,
                        effort: resolveEffortForModel(models, selectedEffort, model),
                        billing: isCodex(model) ? choices.billing : ModelAccessEnumApi.PosthogGateway,
                    })
                }
                onEffortChange={(effort: ReasoningEffortEnumApi) =>
                    save({ model: selectedModel, effort, billing: choices.billing })
                }
                onResetToDefault={() => save({ model: null, effort: null, billing: ModelAccessEnumApi.PosthogGateway })}
                codexBilling={{
                    value: choices.billing,
                    planConnected: codexIntegration?.status === CodexIntegrationStatusEnumApi.Connected,
                    onChange: (billing) => save({ model: selectedModel, effort: selectedEffort, billing }),
                    onConnectPlan: () => openConnectModal(opener),
                }}
            />
            <CodexConnectModal opener={opener} />
        </>
    )
}
