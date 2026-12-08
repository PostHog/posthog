import type { HedgehogModeOptions, HedgehogModeTheme, MountedHedgehogMode } from '../../apps/home/hedgehog-mode'

export type HedgehogModeStatus = 'off' | 'loading' | 'on'

export type HedgehogModeOutcome = { status: 'on' | 'cancelled' } | { status: 'failed'; errorName: string }

export interface HedgehogModeSwitch {
    turnOn: () => Promise<HedgehogModeOutcome>
    turnOff: () => void
    setTheme: (theme: HedgehogModeTheme) => void
}

export function createHedgehogModeSwitch(
    start: (options: HedgehogModeOptions) => Promise<MountedHedgehogMode>,
    { onStatus, onQuit }: { onStatus: (status: HedgehogModeStatus) => void; onQuit: () => void }
): HedgehogModeSwitch {
    // A load or a Quit that belongs to an earlier turn on must not change what the toggle shows.
    let generation = 0
    let game: MountedHedgehogMode | null = null
    let theme: HedgehogModeTheme = 'light'

    const stop = (): void => {
        generation += 1
        game?.unmount()
        game = null
    }

    const turnOff = (): void => {
        stop()
        onStatus('off')
    }

    const turnOn = async (): Promise<HedgehogModeOutcome> => {
        stop()
        const current = generation
        const startTheme = theme
        onStatus('loading')
        try {
            const started = await start({
                theme: startTheme,
                onQuit: () => {
                    if (current === generation) {
                        turnOff()
                        onQuit()
                    }
                },
            })
            if (current !== generation) {
                started.unmount()
                return { status: 'cancelled' }
            }
            if (theme !== startTheme) {
                started.setTheme(theme)
            }
            game = started
            onStatus('on')
            return { status: 'on' }
        } catch (error) {
            if (current !== generation) {
                return { status: 'cancelled' }
            }
            onStatus('off')
            return { status: 'failed', errorName: error instanceof Error ? error.name : 'Error' }
        }
    }

    return {
        turnOn,
        turnOff,
        setTheme: (next) => {
            theme = next
            game?.setTheme(next)
        },
    }
}
