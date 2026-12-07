import { CalendarDays, Check } from 'lucide-react'
import { useRef, useState } from 'react'

import {
    Button,
    NumberFieldGroup,
    NumberFieldInput,
    NumberFieldRoot,
    Popover,
    PopoverContent,
    PopoverTrigger,
    SelectTriggerIcon,
    Separator,
} from '@posthog/quill'

import {
    HOME_BRIEFING_MAX_DAYS,
    HOME_BRIEFING_MIN_DAYS,
    type HomeBriefingDays,
    homePeriodLabel,
} from '../../apps/home-data'

export type HomePeriodSource = 'preset' | 'custom'

export interface HomePeriod {
    days: HomeBriefingDays
    onChange: (days: HomeBriefingDays, source: HomePeriodSource) => void
}

const PRESETS: HomeBriefingDays[] = [1, 7, 14, 30, 90]

export function PeriodPicker({ days, onChange }: HomePeriod): JSX.Element {
    const [open, setOpen] = useState(false)
    const [customDays, setCustomDays] = useState<number | null>(null)
    const currentPresetRef = useRef<HTMLButtonElement>(null)
    const customInputRef = useRef<HTMLInputElement>(null)
    const label = homePeriodLabel(days)
    const isPreset = PRESETS.includes(days)

    const choose = (next: HomeBriefingDays, source: HomePeriodSource): void => {
        setOpen(false)
        if (next !== days) {
            onChange(next, source)
        }
    }

    const applyCustom = (): void => {
        if (customDays !== null) {
            choose(customDays, 'custom')
        }
    }

    return (
        <Popover
            open={open}
            onOpenChange={(nextOpen) => {
                if (nextOpen) {
                    setCustomDays(isPreset ? null : days)
                }
                setOpen(nextOpen)
            }}
        >
            <PopoverTrigger
                aria-label={`Change period, current: ${label}`}
                render={<Button variant="outline" size="sm" />}
            >
                <CalendarDays data-icon="inline-start" aria-hidden />
                {label}
                <SelectTriggerIcon data-icon="inline-end" aria-hidden />
            </PopoverTrigger>
            <PopoverContent
                align="end"
                aria-label="Period"
                initialFocus={(openType) => {
                    if (isPreset) {
                        return currentPresetRef.current
                    }
                    // A touch open skips the number field, because focus there raises the on-screen keyboard.
                    return openType === 'touch' ? true : customInputRef.current
                }}
                className="w-56 gap-1 p-1"
            >
                {PRESETS.map((preset) => (
                    <Button
                        key={preset}
                        ref={preset === days ? currentPresetRef : undefined}
                        variant="default"
                        size="row"
                        left
                        aria-pressed={preset === days}
                        onClick={() => choose(preset, 'preset')}
                    >
                        {homePeriodLabel(preset)}
                        {preset === days ? <Check data-icon="inline-end" aria-hidden className="ms-auto" /> : null}
                    </Button>
                ))}
                <Separator className="my-1" />
                <div role="group" aria-label="Custom period" className="flex items-center gap-2 px-2 pb-1">
                    <span>Last</span>
                    <NumberFieldRoot
                        value={customDays}
                        onValueChange={(value) => setCustomDays(value)}
                        min={HOME_BRIEFING_MIN_DAYS}
                        max={HOME_BRIEFING_MAX_DAYS}
                        format={{ maximumFractionDigits: 0 }}
                        className="w-12"
                    >
                        <NumberFieldGroup className="h-6">
                            <NumberFieldInput
                                ref={customInputRef}
                                aria-label="Number of days"
                                onKeyDown={(event) => {
                                    if (event.key === 'Enter') {
                                        event.preventDefault()
                                        applyCustom()
                                    }
                                }}
                            />
                        </NumberFieldGroup>
                    </NumberFieldRoot>
                    <span>days</span>
                    <Button
                        variant="outline"
                        size="sm"
                        className="ms-auto"
                        disabled={customDays === null}
                        onClick={applyCustom}
                    >
                        Apply
                    </Button>
                </div>
            </PopoverContent>
        </Popover>
    )
}
