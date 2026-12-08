import type { Dashboard } from '../document/dashboardTypes'
import { type EditRun, recordEdit, redoEdit, startHistory, undoEdit } from './dashboardHistory'

const board = (title: string): Dashboard => ({ version: 2, title, tabs: [{ id: 'tab', title: 'Tab', tiles: [] }] })

describe('dashboardHistory', () => {
    it('adds no undo step and keeps what can be redone when an edit changes nothing', () => {
        const undone = undoEdit(recordEdit(startHistory(board('a')), board('b')))

        expect(recordEdit(undone, board('a'))).toBe(undone)
        expect(redoEdit(undone).present.title).toEqual('b')
    })

    it('undoes and redoes in order, and a new edit clears what could be redone', () => {
        const edited = recordEdit(recordEdit(startHistory(board('a')), board('b')), board('c'))
        const back = undoEdit(undoEdit(edited))

        expect(back.present.title).toEqual('a')
        expect(redoEdit(back).present.title).toEqual('b')
        expect(recordEdit(back, board('d')).future).toEqual([])
    })

    it('undoes quick edits in one run as one step, and a pause or another run starts a new step', () => {
        const typing = (key: string, at: number): EditRun => ({ key, at })
        let history = recordEdit(startHistory(board('a')), board('ab'), typing('t1', 0))
        history = recordEdit(history, board('abc'), typing('t1', 1000))
        expect(undoEdit(history).present.title).toEqual('a')

        const paused = recordEdit(history, board('abcd'), typing('t1', 5000))
        const elsewhere = recordEdit(history, board('abcd'), typing('t2', 1500))
        expect([undoEdit(paused), undoEdit(elsewhere)].map((step) => step.present.title)).toEqual(['abc', 'abc'])
    })
})
