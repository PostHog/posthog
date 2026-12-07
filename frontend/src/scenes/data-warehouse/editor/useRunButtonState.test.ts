import { editorRunButtonState, hostRunButtonState } from './useRunButtonState'

describe('run button state', () => {
    describe('host path', () => {
        it.each([
            { name: 'runs when idle', running: false, withCancel: true, cancelLoading: false, ran: 1, cancelled: 0 },
            {
                name: 'cancels while running',
                running: true,
                withCancel: true,
                cancelLoading: false,
                ran: 0,
                cancelled: 1,
            },
            {
                name: 'sends one cancel at a time',
                running: true,
                withCancel: true,
                cancelLoading: true,
                ran: 0,
                cancelled: 0,
            },
            {
                name: 'does nothing while running without a canceller',
                running: true,
                withCancel: false,
                cancelLoading: false,
                ran: 0,
                cancelled: 0,
            },
        ])('$name', ({ running, withCancel, cancelLoading, ran, cancelled }) => {
            const onRunQuery = jest.fn()
            const onCancelQuery = jest.fn()
            const state = hostRunButtonState({
                onRunQuery,
                runQueryLoading: running,
                onCancelQuery: withCancel ? onCancelQuery : undefined,
                cancelQueryLoading: cancelLoading,
            })

            state.onClick()

            expect(state.showCancel).toBe(running && withCancel)
            expect(onRunQuery).toHaveBeenCalledTimes(ran)
            expect(onCancelQuery).toHaveBeenCalledTimes(cancelled)
            expect(state.runOptions).toBeNull()
        })
    })

    describe('editor path', () => {
        const build = (
            responseLoading: boolean,
            allowRunOptions = true
        ): ReturnType<typeof editorRunButtonState> & {
            runQuery: jest.Mock
            cancelQuery: jest.Mock
        } => {
            const runQuery = jest.fn()
            const cancelQuery = jest.fn()
            return {
                ...editorRunButtonState({
                    responseLoading,
                    isSourceQueryLastRun: false,
                    allowRunOptions,
                    runQuery,
                    runSubquery: jest.fn(),
                    cancelQuery,
                }),
                runQuery,
                cancelQuery,
            }
        }

        it('cancels instead of running and hides "Run at cursor" while a query runs', () => {
            const state = build(true)
            state.onClick()

            expect(state.cancelQuery).toHaveBeenCalledTimes(1)
            expect(state.runQuery).not.toHaveBeenCalled()
            expect(state.runOptions).toBeNull()
        })

        it.each([
            { allowRunOptions: true, hasOptions: true },
            { allowRunOptions: false, hasOptions: false },
        ])('offers run options when idle only if allowed ($allowRunOptions)', ({ allowRunOptions, hasOptions }) => {
            const state = build(false, allowRunOptions)
            state.onClick()

            expect(state.runQuery).toHaveBeenCalledTimes(1)
            expect(state.runOptions !== null).toBe(hasOptions)
        })
    })
})
