import { Assets } from 'pixi.js'
import { createRoot } from 'react-dom/client'

import { type HedgeHogMode, type HedgehogModeConfig, HedgehogModeRenderer } from '@posthog/hedgehog-mode'
import spritesUrl from '@posthog/hedgehog-mode/assets/sprites.png'

// Pixi decodes textures in a blob: worker by default. The hosts' Content Security Policy blocks blob: workers, so
// Pixi loads each texture through an <img> element instead.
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

// Each game drives GSAP's global timeline with its own elapsed time, which starts at zero. GSAP holds a new game's
// animations until that time passes the point where the previous game stopped, so each game starts from there.
let gameClockSeconds = 0

export async function mount({ theme, onQuit }: HedgehogModeOptions): Promise<MountedHedgehogMode> {
    // The game swallows a failed sprite load and never draws, so the load happens here, where a failure rejects.
    // The game then reads the same texture from the Assets cache.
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
        // Without this callback the package writes its state to localStorage on the host's sandbox origin. The state
        // comes from these options on each start, so nothing would read it back.
        onStateChange: () => undefined,
        platforms: { selector: '[data-slot="card"]' },
        onQuit: (quitting) => {
            quitting
                .getAllHedgehogs()
                .forEach((hedgehog) => hedgehog.updateSprite('wave', { reset: true, loop: false }))
            setTimeout(onQuit, 1000)
        },
    }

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
                }}
                style={{ position: 'fixed', zIndex: 999998 }}
            />
        )
    }

    render(theme)
    reducedMotion.addEventListener('change', roamUnlessMotionIsReduced)

    return {
        setTheme: render,
        unmount: () => {
            reducedMotion.removeEventListener('change', roamUnlessMotionIsReduced)
            gameClockSeconds = game?.totalElapsedTime ?? gameClockSeconds
            root.unmount()
            container.remove()
        },
    }
}
