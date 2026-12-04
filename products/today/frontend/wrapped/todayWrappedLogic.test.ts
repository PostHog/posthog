import { waitFor } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { sampleScript } from 'products/today/packages/canvas-player/src/index'

import type { WrappedApi } from '../generated/api.schemas'
import { todayWrappedLogic } from './todayWrappedLogic'

const wrapped = (status: WrappedApi['status'], scenes = sampleScript.scenes): WrappedApi => ({
    status,
    year: 2026,
    script: status === 'ready' ? ({ ...sampleScript, scenes } as unknown as WrappedApi['script']) : null,
})

describe('todayWrappedLogic', () => {
    let logic: ReturnType<typeof todayWrappedLogic.build>
    let started: jest.Mock
    let reads: number

    function useAnswers(answers: WrappedApi[] | 404): void {
        const queue = answers === 404 ? [] : [...answers]
        reads = 0
        started = jest.fn(() => [200, wrapped('computing')])
        useMocks({
            get: {
                '/api/projects/:team_id/today/wrapped/': () => {
                    reads += 1
                    return answers === 404 ? [404, {}] : [200, queue.length > 1 ? queue.shift() : queue[0]]
                },
            },
            post: { '/api/projects/:team_id/today/wrapped/generate/': started },
        })
        initKeaTests()
        logic = todayWrappedLogic()
        logic.mount()
    }

    beforeEach(() => jest.useFakeTimers())

    afterEach(() => {
        logic.unmount()
        jest.useRealTimers()
    })

    it.each<[string, WrappedApi[] | 404, boolean, string]>([
        ['hides the banner from people without the Wrapped', 404, false, 'loading'],
        ['offers a Wrapped nobody has started', [wrapped('not_started')], true, 'loading'],
        ['hides the banner when the year has nothing to show', [wrapped('ready', [])], false, 'empty'],
        ['offers a ready Wrapped', [wrapped('ready')], true, 'ready'],
    ])('%s', async (_, answers, bannerShown, stage) => {
        useAnswers(answers)

        await waitFor(() => expect(logic.values.wrappedLoading).toBe(false))

        expect(logic.values).toMatchObject({ bannerShown, stage })
    })

    it('starts a Wrapped nobody has started when it is opened, then polls until it is ready', async () => {
        useAnswers([wrapped('not_started'), wrapped('computing'), wrapped('ready')])
        await waitFor(() => expect(logic.values.wrapped?.status).toBe('not_started'))

        logic.actions.openWrapped()

        await waitFor(() => expect(logic.values.stage).toBe('computing'))
        expect(started).toHaveBeenCalledTimes(1)
        jest.advanceTimersByTime(3000)
        await waitFor(() => expect(reads).toBe(2))
        await waitFor(() => expect(logic.values.wrappedLoading).toBe(false))
        jest.advanceTimersByTime(3000)
        await waitFor(() => expect(logic.values.stage).toBe('ready'))
    })

    it('does not start a ready Wrapped again when it is opened', async () => {
        useAnswers([wrapped('ready')])
        await waitFor(() => expect(logic.values.stage).toBe('ready'))

        logic.actions.openWrapped()

        expect(logic.values.isOpen).toBe(true)
        expect(started).not.toHaveBeenCalled()
    })
})
