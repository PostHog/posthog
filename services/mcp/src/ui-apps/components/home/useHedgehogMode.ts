import { useDocumentTheme } from '@modelcontextprotocol/ext-apps/react'
import { useEffect, useRef, useState } from 'react'

import type * as HedgehogModeEntry from '../../apps/home/hedgehog-mode'
import { canLoadLazyEntries, loadLazyEntry } from '../../lib/lazy-entry'
import { createHedgehogModeSwitch, type HedgehogModeStatus, type HedgehogModeSwitch } from './hedgehog-mode-switch'

export interface HedgehogMode {
    status: HedgehogModeStatus
    turnOn: HedgehogModeSwitch['turnOn']
    turnOff: HedgehogModeSwitch['turnOff']
}

export function useHedgehogMode(onQuit: () => void): HedgehogMode | null {
    const theme = useDocumentTheme()
    const latestOnQuit = useRef(onQuit)
    const [status, setStatus] = useState<HedgehogModeStatus>('off')
    const [modeSwitch] = useState(() =>
        createHedgehogModeSwitch(
            async (options) => (await loadLazyEntry<typeof HedgehogModeEntry>('hedgehog-mode')).mount(options),
            { onStatus: setStatus, onQuit: () => latestOnQuit.current() }
        )
    )

    useEffect(() => {
        latestOnQuit.current = onQuit
    })
    useEffect(() => {
        modeSwitch.setTheme(theme)
    }, [modeSwitch, theme])
    useEffect(() => () => modeSwitch.turnOff(), [modeSwitch])

    if (!canLoadLazyEntries()) {
        return null
    }
    return { status, turnOn: modeSwitch.turnOn, turnOff: modeSwitch.turnOff }
}
