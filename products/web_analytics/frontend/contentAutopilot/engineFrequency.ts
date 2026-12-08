import type { AEOEngineSettingApi, CheckFrequencyEnumApi } from 'products/web_analytics/frontend/generated/api.schemas'

export const FREQUENCY_OPTIONS: { value: CheckFrequencyEnumApi; label: string }[] = [
    { value: 'daily', label: 'Daily' },
    { value: 'every_3_days', label: 'Every 72 hours' },
    { value: 'weekly', label: 'Weekly' },
]

export const frequencyLabel = (frequency: CheckFrequencyEnumApi): string =>
    FREQUENCY_OPTIONS.find((option) => option.value === frequency)?.label ?? frequency

export interface EngineCadence {
    /** One frequency label when every running engine shares it, 'Varies' when they differ, null when none runs. */
    summary: string | null
    engines: { engine: string; label: string }[]
}

export const engineCadence = (
    settings: readonly Pick<AEOEngineSettingApi, 'engine' | 'enabled' | 'available' | 'frequency'>[]
): EngineCadence => {
    const engines = settings
        .filter((setting) => setting.enabled && setting.available)
        .map((setting) => ({ engine: setting.engine, label: frequencyLabel(setting.frequency) }))
    const labels = new Set(engines.map((engine) => engine.label))
    return {
        summary: labels.size === 0 ? null : labels.size === 1 ? [...labels][0] : 'Varies',
        engines,
    }
}
