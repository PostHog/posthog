import type { App, McpUiHostContext } from '@modelcontextprotocol/ext-apps'
import { useCallback, useEffect, useState } from 'react'

type DisplayMode = NonNullable<McpUiHostContext['displayMode']>

interface DisplayState {
    mode: DisplayMode
    available: DisplayMode[]
}

export interface HostDisplayMode {
    isFullscreen: boolean
    /** Whether the host can show the app full screen, which in Claude opens the side panel. */
    supportsFullscreen: boolean
    /** Hosts refuse a mode change that no click or key press started, so call this from an event handler. */
    requestDisplayMode: (mode: DisplayMode) => Promise<void>
}

function readDisplayState(app: App | null | undefined): DisplayState {
    const context = app?.getHostContext()
    return { mode: context?.displayMode ?? 'inline', available: context?.availableDisplayModes ?? [] }
}

/** The host's display mode, kept current as the host changes it. */
export function useHostDisplayMode(app: App | null | undefined): HostDisplayMode {
    const [state, setState] = useState<DisplayState>(() => readDisplayState(app))

    useEffect(() => {
        if (!app) {
            return
        }
        setState(readDisplayState(app))
        const onChange = (context: McpUiHostContext): void =>
            setState((previous) => ({
                mode: context.displayMode ?? previous.mode,
                available: context.availableDisplayModes ?? previous.available,
            }))
        app.addEventListener('hostcontextchanged', onChange)
        return () => app.removeEventListener('hostcontextchanged', onChange)
    }, [app])

    const requestDisplayMode = useCallback(
        async (mode: DisplayMode): Promise<void> => {
            if (!app) {
                return
            }
            try {
                const result = await app.requestDisplayMode({ mode })
                setState((previous) => ({ ...previous, mode: result.mode }))
            } catch {
                // The host refused, so the mode stays as it was.
            }
        },
        [app]
    )

    return {
        isFullscreen: state.mode === 'fullscreen',
        supportsFullscreen: state.available.includes('fullscreen'),
        requestDisplayMode,
    }
}
