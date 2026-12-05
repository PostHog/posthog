import { useActions, useValues } from 'kea'
import { useCallback, useId } from 'react'

import api from 'lib/api'
import { CodexConnectModal } from 'scenes/settings/user/CodexConnectModal'
import { personalCodexIntegrationLogic } from 'scenes/settings/user/personalCodexIntegrationLogic'

import { CodexIntegrationStatusEnumApi } from '~/generated/core/api.schemas'

import { ComposerBillingIndicator } from 'products/posthog_ai/frontend/api/primitives'
import {
    ModelAccessEnumApi,
    type ModelChoiceApi,
    RuntimeAdapterEnumApi,
} from 'products/tasks/frontend/generated/api.schemas'

import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { replicaUrl } from './replica'
import { useHogsResource } from './useHogsResource'

interface HogChatModels {
    models: ModelChoiceApi[]
    selected: string | null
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
}): JSX.Element {
    const url = `${replicaUrl(project)}/topics/${hog}/models/`
    const resource = useHogsResource(
        useCallback((signal: AbortSignal) => api.get<HogChatModels>(url, { signal }), [url])
    )
    const { codexIntegration } = useValues(personalCodexIntegrationLogic)
    const { openConnectModal } = useActions(personalCodexIntegrationLogic)
    const opener = `hogs:${useId()}`
    const choices = resource.value
    const value = { model: choices?.selected ?? null, effort: choices?.effort ?? null }
    const resolved = useResolvedHogModel(choices?.models, value)
    const billing = choices?.billing ?? ModelAccessEnumApi.PosthogGateway
    const isCodex = (model: string | null): boolean =>
        choices?.models.find((option) => option.model === model)?.runtime_adapter === RuntimeAdapterEnumApi.Codex
    const ownPlan = billing === ModelAccessEnumApi.OwnSubscription

    const save = (next: HogModelSelection & { billing: ModelAccessEnumApi }): void =>
        void perform(async () => {
            await api.put(url, next)
            resource.retry()
        })

    return (
        <>
            {ownPlan && isCodex(resolved.model) && <ComposerBillingIndicator ownPlan />}
            <HogModelChoice
                models={choices?.models}
                error={resource.error}
                onRetry={resource.retry}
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
