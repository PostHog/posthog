import type { AEOEngineSettingApi, CheckFrequencyEnumApi } from 'products/web_analytics/frontend/generated/api.schemas'

export const FREQUENCY_OPTIONS: { value: CheckFrequencyEnumApi; label: string }[] = [
    { value: 'daily', label: 'Daily' },
    { value: 'every_3_days', label: 'Every 72 hours' },
    { value: 'weekly', label: 'Weekly' },
]

export const frequencyLabel = (frequency: CheckFrequencyEnumApi): string =>
    FREQUENCY_OPTIONS.find((option) => option.value === frequency)?.label ?? frequency

export interface EngineCadence {
    engines: { engine: string; label: string }[]
}

export const engineCadence = (
    settings: readonly Pick<AEOEngineSettingApi, 'engine' | 'enabled' | 'available' | 'frequency'>[]
): EngineCadence => {
    const engines = settings
        .filter((setting) => setting.enabled && setting.available)
        .map((setting) => ({ engine: setting.engine, label: frequencyLabel(setting.frequency) }))
    return { engines }
}
