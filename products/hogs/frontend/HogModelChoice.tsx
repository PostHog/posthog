import './hogChat.scss'

import { useValues } from 'kea'

import { Button, Skeleton } from '@posthog/quill'

import {
    DEFAULT_COMPOSER_MODEL,
    resolveEffortForModel,
    taskRunDefaultsLogic,
} from 'products/posthog_ai/frontend/api/logics'
import {
    ComposerModelEffortPickers,
    type ComposerModelEffortPickersProps,
} from 'products/posthog_ai/frontend/api/primitives'
import type { ModelChoiceApi, ReasoningEffortEnumApi } from 'products/tasks/frontend/generated/api.schemas'

export interface HogModelSelection {
    model: string | null
    effort: string | null
}

export interface ResolvedHogModel {
    model: string
    effort: ReasoningEffortEnumApi
    isDefault: boolean
    defaultAvailable: boolean
}

export function useResolvedHogModel(
    models: ModelChoiceApi[] | undefined,
    value: HogModelSelection,
    preferred?: HogModelSelection
): ResolvedHogModel {
    const { defaultModel, defaultEffort } = useValues(taskRunDefaultsLogic)
    const offered = models ?? []
    const defaultChoice = offered.find((option) => option.model === (defaultModel ?? DEFAULT_COMPOSER_MODEL))?.model
    const fallback =
        offered.find((option) => option.model === preferred?.model)?.model ??
        defaultChoice ??
        offered[0]?.model ??
        DEFAULT_COMPOSER_MODEL
    const model = value.model ?? fallback
    const effort = resolveEffortForModel(offered, value.effort ?? preferred?.effort ?? defaultEffort, model)
    return { model, effort, isDefault: !value.model, defaultAvailable: Boolean(defaultChoice) }
}

export function HogModelChoice({
    models,
    error,
    onRetry,
    value,
    preferred,
    onChange,
    codexBilling,
}: {
    models: ModelChoiceApi[] | undefined
    error?: string
    onRetry: () => void
    value: HogModelSelection
    preferred?: HogModelSelection
    onChange: (next: HogModelSelection) => void
    codexBilling?: ComposerModelEffortPickersProps['codexBilling']
}): JSX.Element {
    const { defaultModel, myConfigLoading } = useValues(taskRunDefaultsLogic)
    const resolved = useResolvedHogModel(models, value, preferred)
    if (error) {
        return (
            <span className="HogsModelError" role="alert">
                <Button type="button" size="sm" disabled aria-label="Model and reasoning">
                    Could not load models
                </Button>
                <Button type="button" size="sm" variant="link-muted" onClick={onRetry}>
                    Retry
                </Button>
            </span>
        )
    }
    if (!models) {
        return <Skeleton className="HogsModelSkeleton" />
    }
    return (
        <ComposerModelEffortPickers
            models={models}
            selectedModel={resolved.model}
            defaultModel={defaultModel}
            isDefaultModelLoading={myConfigLoading}
            isDefaultSelection={resolved.isDefault}
            selectedEffort={resolved.effort}
            onModelChange={(model) =>
                onChange({ model, effort: resolveEffortForModel(models, resolved.effort, model) })
            }
            onEffortChange={(effort) => onChange({ model: resolved.model, effort })}
            onResetToDefault={() => onChange({ model: null, effort: null })}
            codexBilling={codexBilling}
        />
    )
}
