import type { LemonSelectOptions } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import type { WidgetGenerateRequestApi } from 'products/notebooks/frontend/generated/api.schemas'

export type WidgetModel = NonNullable<WidgetGenerateRequestApi['model']>

export const DEFAULT_WIDGET_MODEL: WidgetModel = 'claude-sonnet-5-5'
export const NOTEBOOK_APP_MODEL = 'claude-opus-5-5'
export const DEFAULT_WIDGET_PROMPT = 'Create an interactive visualization of the data in this notebook.'
export const MAX_WIDGET_PROMPT_LENGTH = 20_000
export const MAX_WIDGET_EFFECTIVE_PROMPT_LENGTH = 50_000

export type WidgetModelInfo = {
    name: string
    estimateLabel?: string
    estimatedSeconds?: number
}

export const WIDGET_MODEL_INFO: Record<WidgetModel, WidgetModelInfo> = {
    'claude-haiku-5-5': {
        name: 'Claude Haiku 5.5',
    },
    'claude-sonnet-5': {
        name: 'Claude Sonnet 5',
        estimateLabel: '~3 min',
        estimatedSeconds: 180,
    },
    'claude-sonnet-5-5': {
        name: 'Claude Sonnet 5.5',
    },
    'claude-opus-5-5': {
        name: 'Claude Opus 5.5',
    },
}

export function isWidgetModel(model: string | null | undefined): model is WidgetModel {
    return model !== null && model !== undefined && model in WIDGET_MODEL_INFO
}

const WIDGET_MODEL_OPTIONS: LemonSelectOptions<WidgetModel> = [
    {
        value: 'claude-haiku-5-5',
        label: WIDGET_MODEL_INFO['claude-haiku-5-5'].name,
    },
    {
        value: 'claude-sonnet-5',
        label: WIDGET_MODEL_INFO['claude-sonnet-5'].name,
    },
    {
        value: 'claude-sonnet-5-5',
        label: WIDGET_MODEL_INFO['claude-sonnet-5-5'].name,
    },
]

const APP_MODEL_OPTIONS: LemonSelectOptions<WidgetModel> = [
    ...WIDGET_MODEL_OPTIONS,
    { value: NOTEBOOK_APP_MODEL, label: WIDGET_MODEL_INFO[NOTEBOOK_APP_MODEL].name },
]

export function useWidgetModelOptions(selected: WidgetModel | undefined): LemonSelectOptions<WidgetModel> {
    const appBuilderEnabled = useFeatureFlag('NOTEBOOK_APP_BUILDER')
    return appBuilderEnabled || selected === NOTEBOOK_APP_MODEL ? APP_MODEL_OPTIONS : WIDGET_MODEL_OPTIONS
}
