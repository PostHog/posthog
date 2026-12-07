import { getNotebookRunAllButtonState } from './notebookRunAllButtonState'

describe('getNotebookRunAllButtonState', () => {
    const idle = {
        isMarkdownNotebook: true,
        hasRunnableCells: true,
        isRunning: false,
        isStarting: false,
        isInterrupting: false,
        isShared: false,
        progressLabel: null,
    }

    it.each([
        ['a legacy notebook', { isMarkdownNotebook: false }],
        ['a notebook with nothing to run', { hasRunnableCells: false }],
    ])('hides the button for %s', (_case, overrides) => {
        expect(getNotebookRunAllButtonState({ ...idle, ...overrides })).toBeNull()
    })

    it.each([
        ['idle', {}, { mode: 'run', loading: false, disabledReason: undefined }],
        ['starting', { isStarting: true }, { mode: 'run', loading: true, disabledReason: 'Starting the run' }],
        [
            'shared',
            { isShared: true },
            { mode: 'run', loading: false, disabledReason: 'You can only run cells in the notebook itself' },
        ],
        [
            'running',
            { isRunning: true, progressLabel: 'Running 2 of 5' },
            { mode: 'stop', loading: false, disabledReason: undefined, tooltip: 'Running 2 of 5' },
        ],
        [
            'stopping',
            { isRunning: true, isInterrupting: true },
            { mode: 'stop', loading: true, disabledReason: 'Stopping the run', tooltip: 'Stop the run' },
        ],
    ])('shows the %s state', (_case, overrides, expected) => {
        expect(getNotebookRunAllButtonState({ ...idle, ...overrides })).toMatchObject(expected)
    })
})
