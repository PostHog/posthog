import { HotKeyOrModifier } from '~/types'

export const SHORTCUTS_MODAL_TITLE = 'Keyboard shortcuts'
export const SHORTCUTS_MODAL_DESCRIPTION =
    'A selected cell is in command mode. Press Enter to edit it, and Escape to go back.'

export type NotebookJupyterShortcut = {
    /** Each entry is one key press. The entries are alternatives, unless `sequence` is set. */
    keys: HotKeyOrModifier[][]
    description: string
    sequence?: boolean
}

export const COMMAND_MODE_SHORTCUTS: NotebookJupyterShortcut[] = [
    { keys: [['enter']], description: 'Edit the selected cell' },
    { keys: [['shift', 'enter']], description: 'Run the cell and select the next one' },
    { keys: [['command', 'enter']], description: 'Run the cell' },
    { keys: [['option', 'enter']], description: 'Run the cell and insert a new one below' },
    { keys: [['a']], description: 'Insert a cell above' },
    { keys: [['b']], description: 'Insert a cell below' },
    { keys: [['d'], ['d']], sequence: true, description: 'Delete the cell' },
    { keys: [['z']], description: 'Undo the last cell deletion' },
    { keys: [['c']], description: 'Copy the cell' },
    { keys: [['x']], description: 'Cut the cell' },
    { keys: [['v']], description: 'Paste the cell below' },
    { keys: [['shift', 'v']], description: 'Paste the cell above' },
    { keys: [['shift', 'm']], description: 'Merge the selected cells, or the cell and the one below' },
    { keys: [['m']], description: 'Change the cell to markdown' },
    { keys: [['y']], description: 'Change the cell to code' },
    { keys: [['k'], ['arrowup']], description: 'Select the cell above' },
    { keys: [['j'], ['arrowdown']], description: 'Select the cell below' },
    {
        keys: [
            ['shift', 'arrowup'],
            ['shift', 'arrowdown'],
        ],
        description: 'Select several cells',
    },
    { keys: [['command', 'shift', 'arrowup']], description: 'Move the cell up' },
    { keys: [['command', 'shift', 'arrowdown']], description: 'Move the cell down' },
    { keys: [['i'], ['i']], sequence: true, description: 'Interrupt the running cell' },
    { keys: [['0'], ['0']], sequence: true, description: 'Restart the kernel' },
    { keys: [['o']], description: 'Show or hide the output' },
    { keys: [['l']], description: 'Show or hide line numbers' },
    { keys: [['h']], description: 'Show keyboard shortcuts' },
]

export const EDIT_MODE_SHORTCUTS: NotebookJupyterShortcut[] = [
    { keys: [['escape']], description: 'Leave the editor and select the cell' },
    { keys: [['shift', 'enter']], description: 'Insert a line break in text; run and advance in code' },
    { keys: [['command', 'enter']], description: 'Run the cell' },
    { keys: [['option', 'enter']], description: 'Run the cell and insert a new one below' },
    { keys: [['command', 'shift', 'minus']], description: 'Split the cell at the cursor' },
    { keys: [['tab']], description: 'Complete the name at the cursor' },
    { keys: [['shift', 'tab']], description: 'Show the docs for the name at the cursor' },
    { keys: [['command', 'forwardslash']], description: 'Comment or uncomment the selected lines' },
    { keys: [['command', 's']], description: 'Save the notebook' },
]
