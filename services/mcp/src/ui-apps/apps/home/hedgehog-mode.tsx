import { Assets } from 'pixi.js'
import { createRoot } from 'react-dom/client'

import { type HedgeHogMode, type HedgehogModeConfig, HedgehogModeRenderer } from '@posthog/hedgehog-mode'
import spritesUrl from '@posthog/hedgehog-mode/assets/sprites.png'

// The hosts' Content Security Policy blocks the blob: worker that Pixi decodes textures in by default.
Assets.setPreferences({ preferCreateImageBitmap: false })

export type HedgehogModeTheme = 'light' | 'dark'

export interface HedgehogModeOptions {
    theme: HedgehogModeTheme
    onQuit: () => void
}

export interface MountedHedgehogMode {
    setTheme: (theme: HedgehogModeTheme) => void
    unmount: () => void
}

const PLAYER_ID = 'player'
const START_TIMEOUT_MS = 10_000

// Each game drives GSAP's global timeline with a clock that starts at zero, and GSAP holds a new game's animations
// until that clock passes the time where the last game stopped. So each game starts its clock from there.
let gameClockSeconds = 0

export async function mount({ theme, onQuit }: HedgehogModeOptions): Promise<MountedHedgehogMode> {
    // The game ignores a failed sprite load and never draws, so the sprites load first, where a failure rejects.
    await Assets.load(spritesUrl)

    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)')
    let game: HedgeHogMode | null = null
    const roamUnlessMotionIsReduced = (): void => {
        game?.stateManager?.setHedgehog({ id: PLAYER_ID, ai_enabled: !reducedMotion.matches })
    }

    const config: HedgehogModeConfig = {
        assetsUrl: new URL('.', spritesUrl).href.replace(/\/$/, ''),
        state: {
            options: { id: PLAYER_ID, player: true, controls_enabled: true, ai_enabled: !reducedMotion.matches },
        },
        // Without this no-op, the package saves its state to localStorage on the host's sandbox origin.
        onStateChange: () => undefined,
        platforms: { selector: '[data-slot="card"]' },
        onQuit: (quitting) => {
            quitting
                .getAllHedgehogs()
                .forEach((hedgehog) => hedgehog.updateSprite('wave', { reset: true, loop: false }))
            setTimeout(onQuit, 1000)
        },
    }

    let markStarted = (): void => undefined
    const started = new Promise<void>((resolve, reject) => {
        markStarted = resolve
        setTimeout(() => reject(new DOMException("Hedgehog mode didn't start", 'TimeoutError')), START_TIMEOUT_MS)
    })

    const container = document.body.appendChild(document.createElement('div'))
    const root = createRoot(container)
    const render = (currentTheme: HedgehogModeTheme): void => {
        root.render(
            <HedgehogModeRenderer
                config={config}
                theme={currentTheme}
                onGameReady={(ready) => {
                    ready.totalElapsedTime = gameClockSeconds
                    game = ready
                    markStarted()
                }}
                style={{ position: 'fixed', zIndex: 999998 }}
            />
        )
    }
    const unmount = (): void => {
        reducedMotion.removeEventListener('change', roamUnlessMotionIsReduced)
        gameClockSeconds = game?.totalElapsedTime ?? gameClockSeconds
        root.unmount()
        container.remove()
    }

    render(theme)
    reducedMotion.addEventListener('change', roamUnlessMotionIsReduced)
    try {
        await started
    } catch (error) {
        unmount()
        throw error
    }
    return { setTheme: render, unmount }
}
