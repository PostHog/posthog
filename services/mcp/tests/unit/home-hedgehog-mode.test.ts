import { describe, expect, it } from 'vitest'

import type { MountedHedgehogMode } from '@/ui-apps/apps/home/hedgehog-mode'
import { createHedgehogModeSwitch, type HedgehogModeStatus } from '@/ui-apps/components/home/hedgehog-mode-switch'

function fakePage(): { games: Set<MountedHedgehogMode>; mount: () => MountedHedgehogMode } {
    const games = new Set<MountedHedgehogMode>()
    return {
        games,
        mount: () => {
            const game: MountedHedgehogMode = { setTheme: () => undefined, unmount: () => void games.delete(game) }
            games.add(game)
            return game
        },
    }
}

describe('hedgehog mode', () => {
    it('leaves no hedgehog on the page when it is turned off while it loads', async () => {
        const page = fakePage()
        const statuses: HedgehogModeStatus[] = []
        let finishLoading = (): void => undefined
        const loading = new Promise<void>((resolve) => {
            finishLoading = resolve
        })
        const modeSwitch = createHedgehogModeSwitch(
            async () => {
                await loading
                return page.mount()
            },
            (status) => statuses.push(status)
        )

        const turningOn = modeSwitch.setEnabled(true)
        await modeSwitch.setEnabled(false)
        finishLoading()

        expect(await turningOn).toBe(false)
        expect(page.games.size).toBe(0)
        expect(statuses).toEqual(['loading', 'off'])
    })

    it('turns off when the current game quits, but not when an earlier game quits late', async () => {
        const page = fakePage()
        const statuses: HedgehogModeStatus[] = []
        let quitLatestGame = (): void => undefined
        const modeSwitch = createHedgehogModeSwitch(
            async (onQuit) => {
                quitLatestGame = onQuit
                return page.mount()
            },
            (status) => statuses.push(status)
        )

        await modeSwitch.setEnabled(true)
        const quitFirstGame = quitLatestGame
        await modeSwitch.setEnabled(false)
        await modeSwitch.setEnabled(true)

        quitFirstGame()
        expect(page.games.size).toBe(1)
        expect(statuses.at(-1)).toBe('on')

        quitLatestGame()
        expect(page.games.size).toBe(0)
        expect(statuses.at(-1)).toBe('off')
    })
})
