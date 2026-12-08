import { useDocumentTheme } from '@modelcontextprotocol/ext-apps/react'
import { useEffect, useRef, useState } from 'react'

import type * as HedgehogModeEntry from '../../apps/home/hedgehog-mode'
import { canLoadLazyEntries, loadLazyEntry } from '../../lib/lazy-entry'
import { createHedgehogModeSwitch, type HedgehogModeStatus, type HedgehogModeSwitch } from './hedgehog-mode-switch'

export interface HedgehogMode {
    status: HedgehogModeStatus
    setEnabled: HedgehogModeSwitch['setEnabled']
}

export function useHedgehogMode(): HedgehogMode | null {
    const theme = useDocumentTheme()
    const themeRef = useRef(theme)
    const [status, setStatus] = useState<HedgehogModeStatus>('off')
    const [modeSwitch] = useState(() =>
        createHedgehogModeSwitch(async (onQuit) => {
            const entry = await loadLazyEntry<typeof HedgehogModeEntry>('hedgehog-mode')
            return entry.mount({ theme: themeRef.current, onQuit })
        }, setStatus)
    )

    useEffect(() => {
        themeRef.current = theme
        modeSwitch.setTheme(theme)
    }, [modeSwitch, theme])

    useEffect(() => () => void modeSwitch.setEnabled(false), [modeSwitch])

    if (!canLoadLazyEntries()) {
        return null
    }
    return { status, setEnabled: modeSwitch.setEnabled }
}
