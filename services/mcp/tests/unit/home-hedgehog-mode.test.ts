import { describe, expect, it } from 'vitest'

import type { HedgehogModeOptions, HedgehogModeTheme, MountedHedgehogMode } from '@/ui-apps/apps/home/hedgehog-mode'
import { createHedgehogModeSwitch, type HedgehogModeStatus } from '@/ui-apps/components/home/hedgehog-mode-switch'

interface FakeGame extends MountedHedgehogMode {
    theme: HedgehogModeTheme
}

function fakePage(): { games: Set<FakeGame>; mount: (options: HedgehogModeOptions) => FakeGame } {
    const games = new Set<FakeGame>()
    return {
        games,
        mount: ({ theme }) => {
            const game: FakeGame = {
                theme,
                setTheme: (next) => {
                    game.theme = next
                },
                unmount: () => void games.delete(game),
            }
            games.add(game)
            return game
        },
    }
}

function loadGate(): { passed: Promise<void>; open: () => void } {
    let open = (): void => undefined
    const passed = new Promise<void>((resolve) => {
        open = resolve
    })
    return { passed, open }
}

describe('hedgehog mode', () => {
    it.each([
        {
            name: 'cancels a turn on that is turned off before the load finishes',
            turnOff: true,
            loadError: null,
            outcome: { status: 'cancelled' },
        },
        {
            name: 'cancels a turn on that is turned off before the load fails',
            turnOff: true,
            loadError: new TypeError('no sprites'),
            outcome: { status: 'cancelled' },
        },
        {
            name: 'turns off and reports the error when the load fails',
            turnOff: false,
            loadError: new TypeError('no sprites'),
            outcome: { status: 'failed', errorName: 'TypeError' },
        },
    ])('$name', async ({ turnOff, loadError, outcome }) => {
        const page = fakePage()
        const statuses: HedgehogModeStatus[] = []
        const gate = loadGate()
        const modeSwitch = createHedgehogModeSwitch(
            async (options) => {
                await gate.passed
                if (loadError) {
                    throw loadError
                }
                return page.mount(options)
            },
            { onStatus: (status) => statuses.push(status), onQuit: () => undefined }
        )

        const turningOn = modeSwitch.turnOn()
        if (turnOff) {
            modeSwitch.turnOff()
        }
        gate.open()

        expect(await turningOn).toEqual(outcome)
        expect(page.games.size).toBe(0)
        expect(statuses).toEqual(['loading', 'off'])
    })

    it('turns off when the current game quits, but not when an earlier game quits late', async () => {
        const page = fakePage()
        const statuses: HedgehogModeStatus[] = []
        let quits = 0
        let quitLatestGame = (): void => undefined
        const modeSwitch = createHedgehogModeSwitch(
            async (options) => {
                quitLatestGame = options.onQuit
                return page.mount(options)
            },
            {
                onStatus: (status) => statuses.push(status),
                onQuit: () => {
                    quits += 1
                },
            }
        )

        await modeSwitch.turnOn()
        const quitFirstGame = quitLatestGame
        modeSwitch.turnOff()
        await modeSwitch.turnOn()

        quitFirstGame()
        expect(page.games.size).toBe(1)
        expect(statuses.at(-1)).toBe('on')
        expect(quits).toBe(0)

        quitLatestGame()
        expect(page.games.size).toBe(0)
        expect(statuses.at(-1)).toBe('off')
        expect(quits).toBe(1)
    })

    it('draws the theme the page has when the load finishes', async () => {
        const page = fakePage()
        const gate = loadGate()
        const modeSwitch = createHedgehogModeSwitch(
            async (options) => {
                await gate.passed
                return page.mount(options)
            },
            { onStatus: () => undefined, onQuit: () => undefined }
        )

        modeSwitch.setTheme('light')
        const turningOn = modeSwitch.turnOn()
        modeSwitch.setTheme('dark')
        gate.open()
        await turningOn

        expect([...page.games].map((game) => game.theme)).toEqual(['dark'])
    })
})
