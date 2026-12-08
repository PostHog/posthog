import type { HedgehogModeTheme, MountedHedgehogMode } from '../../apps/home/hedgehog-mode'

export type HedgehogModeStatus = 'off' | 'loading' | 'on' | 'failed'

export interface HedgehogModeSwitch {
    // Resolves to whether hedgehog mode turned on.
    setEnabled: (enabled: boolean) => Promise<boolean>
    setTheme: (theme: HedgehogModeTheme) => void
}

export function createHedgehogModeSwitch(
    start: (onQuit: () => void) => Promise<MountedHedgehogMode>,
    onStatus: (status: HedgehogModeStatus) => void
): HedgehogModeSwitch {
    // Each turn on or off starts a new generation. A game that finishes loading, or quits, after a later change
    // belongs to an old generation and must not change what the toggle shows.
    let generation = 0
    let game: MountedHedgehogMode | null = null

    const turnOff = (): void => {
        generation += 1
        game?.unmount()
        game = null
        onStatus('off')
    }

    const turnOn = async (): Promise<boolean> => {
        const current = ++generation
        onStatus('loading')
        try {
            const started = await start(() => {
                if (current === generation) {
                    turnOff()
                }
            })
            if (current !== generation) {
                started.unmount()
                return false
            }
            game = started
            onStatus('on')
            return true
        } catch {
            if (current === generation) {
                onStatus('failed')
            }
            return false
        }
    }

    return {
        setEnabled: async (enabled) => {
            if (enabled) {
                return turnOn()
            }
            turnOff()
            return false
        },
        setTheme: (theme) => game?.setTheme(theme),
    }
}
