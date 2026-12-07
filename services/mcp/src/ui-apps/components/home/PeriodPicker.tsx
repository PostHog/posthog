import { CalendarDays } from 'lucide-react'
import { useId, useLayoutEffect, useRef, useState } from 'react'

import {
    Button,
    Field,
    FieldError,
    FieldLabel,
    InputGroup,
    InputGroupAddon,
    InputGroupNumberInput,
    InputGroupText,
    ItemRadio,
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
const CUSTOM_DAYS_ERROR = `Enter a whole number from ${HOME_BRIEFING_MIN_DAYS} to ${HOME_BRIEFING_MAX_DAYS}`

function isPeriodDays(value: number): boolean {
    return Number.isInteger(value) && value >= HOME_BRIEFING_MIN_DAYS && value <= HOME_BRIEFING_MAX_DAYS
}

export function PeriodPicker({ days, onChange }: HomePeriod): JSX.Element {
    const [open, setOpen] = useState(false)
    const [customDays, setCustomDays] = useState<number | null>(null)
    const [customUnparsed, setCustomUnparsed] = useState(false)
    const customParsedRef = useRef(false)
    const currentPresetRef = useRef<HTMLButtonElement>(null)
    const customInputRef = useRef<HTMLInputElement>(null)
    const customInputId = useId()
    const customErrorId = useId()
    const label = homePeriodLabel(days)
    const isPreset = PRESETS.includes(days)
    const customInvalid = customUnparsed || (customDays !== null && !isPeriodDays(customDays))

    // InputGroupNumberInput passes its props to the number field's root element, not to the input,
    // so the input's validity attributes are set on the input here.
    useLayoutEffect(() => {
        const input = customInputRef.current
        if (!input) {
            return
        }
        if (customInvalid) {
            input.setAttribute('aria-invalid', 'true')
            input.setAttribute('aria-describedby', customErrorId)
        } else {
            input.removeAttribute('aria-invalid')
            input.removeAttribute('aria-describedby')
        }
    }, [customInvalid, customErrorId])

    const choose = (next: HomeBriefingDays, source: HomePeriodSource): void => {
        setOpen(false)
        if (next !== days) {
            onChange(next, source)
        }
    }

    const applyCustom = (): void => {
        if (!customUnparsed && customDays !== null && isPeriodDays(customDays)) {
            choose(customDays, 'custom')
        }
    }

    return (
        <Popover
            open={open}
            onOpenChange={(nextOpen) => {
                if (nextOpen) {
                    setCustomDays(isPreset ? null : days)
                    setCustomUnparsed(false)
                }
                setOpen(nextOpen)
            }}
        >
            <PopoverTrigger aria-label={`${label}, change period`} render={<Button variant="outline" size="sm" />}>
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
                <div role="radiogroup" aria-label="Preset periods" className="flex flex-col">
                    {PRESETS.map((preset) => (
                        <ItemRadio
                            key={preset}
                            ref={preset === days ? currentPresetRef : undefined}
                            aria-checked={preset === days}
                            onClick={() => choose(preset, 'preset')}
                        >
                            {homePeriodLabel(preset)}
                        </ItemRadio>
                    ))}
                </div>
                <Separator className="my-1" />
                <Field className="px-2 pb-1">
                    <FieldLabel htmlFor={customInputId} className="sr-only">
                        Custom period in days
                    </FieldLabel>
                    <div className="flex items-center gap-2">
                        <InputGroup
                            size="sm"
                            // The number field keeps its last value while the typed text doesn't parse, such as a
                            // lone "-". These handlers run before and after the field's own change handler, so an
                            // edit that ends without onValueChange is one the field couldn't parse.
                            onChangeCapture={() => {
                                customParsedRef.current = false
                            }}
                            onChange={() => setCustomUnparsed(!customParsedRef.current)}
                        >
                            <InputGroupAddon align="inline-start">
                                <InputGroupText>Last</InputGroupText>
                            </InputGroupAddon>
                            <InputGroupNumberInput
                                id={customInputId}
                                inputRef={customInputRef}
                                value={customDays}
                                onValueChange={(value) => {
                                    customParsedRef.current = true
                                    setCustomDays(value)
                                    setCustomUnparsed(false)
                                }}
                                min={HOME_BRIEFING_MIN_DAYS}
                                max={HOME_BRIEFING_MAX_DAYS}
                                allowOutOfRange
                                onKeyDown={(event) => {
                                    if (event.key === 'Enter') {
                                        event.preventDefault()
                                        applyCustom()
                                    }
                                }}
                            />
                            <InputGroupAddon align="inline-end">
                                <InputGroupText>days</InputGroupText>
                            </InputGroupAddon>
                        </InputGroup>
                        <Button
                            variant="outline"
                            disabledReason={
                                customInvalid
                                    ? CUSTOM_DAYS_ERROR
                                    : customDays === null
                                      ? 'Enter a number of days'
                                      : undefined
                            }
                            onClick={applyCustom}
                        >
                            Apply
                        </Button>
                    </div>
                    {customInvalid ? <FieldError id={customErrorId}>{CUSTOM_DAYS_ERROR}</FieldError> : null}
                </Field>
            </PopoverContent>
        </Popover>
    )
}
