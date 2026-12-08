import { PawPrint } from 'lucide-react'

import { Spinner, Toggle, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import type { HedgehogModeStatus } from './hedgehog-mode-switch'

export interface HomeHedgehogMode {
    status: HedgehogModeStatus
    onChange: (enabled: boolean) => void
}

export function HedgehogModeToggle({ status, onChange }: HomeHedgehogMode): JSX.Element {
    const loading = status === 'loading'
    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <Toggle
                        size="sm"
                        aria-label="Hedgehog mode"
                        aria-busy={loading}
                        pressed={loading || status === 'on'}
                        onPressedChange={onChange}
                    >
                        {loading ? <Spinner aria-hidden /> : <PawPrint aria-hidden />}
                    </Toggle>
                }
            />
            <TooltipContent>Hedgehog mode</TooltipContent>
        </Tooltip>
    )
}
