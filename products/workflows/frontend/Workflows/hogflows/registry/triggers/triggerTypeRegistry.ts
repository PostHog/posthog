import { FeatureFlagKey } from 'lib/constants'

export type EventTriggerConfig = {
    type: 'event'
    filters: {
        events?: any[]
        properties?: any[]
        actions?: any[]
        filter_test_accounts?: boolean
    }
}

export type TriggerFrequencyOption = {
    value: string | null
    label: string
    shortLabel?: string
    fixedTtl?: number
}

const MASKING_HASH_PER_PERSON_PER_DAY = "{concat(toString(person.id), '-', formatDateTime(now(), '%Y-%m-%d'))}"
const CALENDAR_DAY_TTL = 24 * 60 * 60

export const PERSON_FREQUENCY_OPTIONS: TriggerFrequencyOption[] = [
    { value: null, label: 'Every time the trigger fires' },
    { value: '{person.id}', label: 'One time per period', shortLabel: 'One time' },
    { value: MASKING_HASH_PER_PERSON_PER_DAY, label: 'Once per calendar day', fixedTtl: CALENDAR_DAY_TTL },
]

export type TriggerTypeDefinition = {
    value: string
    label: string
    icon: JSX.Element
    description: string
    group?: string
    featureFlag?: FeatureFlagKey
    matchConfig?: (config: any) => boolean
    buildConfig: () => Record<string, any>
    ConfigComponent?: React.ComponentType<{ node: any }>
    validate?: (config: any) => { valid: boolean; errors: Record<string, string> } | null
    frequencyOptions?: TriggerFrequencyOption[]
    frequencyDescription?: string
    showExitConditions?: boolean
}

const triggerTypeDefinitions: TriggerTypeDefinition[] = []

export function registerTriggerType(definition: TriggerTypeDefinition): void {
    if (triggerTypeDefinitions.some((d) => d.value === definition.value)) {
        return
    }
    triggerTypeDefinitions.push(definition)
}

export function getRegisteredTriggerTypes(): TriggerTypeDefinition[] {
    return triggerTypeDefinitions
}

export function getTriggerDisplayType(config: { type: string }): string {
    const match = triggerTypeDefinitions.find((t) => t.matchConfig?.(config))
    return match ? match.value : config.type
}
