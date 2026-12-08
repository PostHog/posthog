import { initKeaTests } from '~/test/init'

import { sqlEditorLayoutLogic } from './sqlEditorLayoutLogic'

describe('sqlEditorLayoutLogic', () => {
    let logic: ReturnType<typeof sqlEditorLayoutLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = sqlEditorLayoutLogic()
        logic.mount()
        logic.actions.resetLayout()
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        { docked: true, overlayOpen: false },
        { docked: false, overlayOpen: true },
    ])('opening a tab floats the panel only when it cannot dock (docked: $docked)', ({ docked, overlayOpen }) => {
        logic.actions.setInspectorDocked(docked)
        logic.actions.setInspectorTab('history')

        expect(logic.values.inspectorOverlayOpen).toBe(overlayOpen)
        expect(logic.values.layout.inspector).toMatchObject({ open: true, activeTab: 'history' })
    })

    it('does not float a panel opened while docked once the workspace narrows', () => {
        logic.actions.setInspectorDocked(true)
        logic.actions.setInspectorTab('history')
        logic.actions.setInspectorDocked(false)

        expect(logic.values.inspectorOverlayOpen).toBe(false)
    })

    it('closes the floating panel when the workspace becomes wide enough to dock', () => {
        logic.actions.setInspectorDocked(false)
        logic.actions.setInspectorOverlayOpen(true)
        logic.actions.setInspectorDocked(true)

        expect(logic.values.inspectorOverlayOpen).toBe(false)
    })

    it.each(['setInspectorSide', 'resetLayout'] as const)('%s drops the saved panel sizes', (action) => {
        logic.actions.setWorkspaceSizes({ query: 70, inspector: 30 })
        expect(logic.values.inspectorWidth).toBe(30)

        if (action === 'setInspectorSide') {
            logic.actions.setInspectorSide('left')
        } else {
            logic.actions.resetLayout()
        }

        expect(logic.values.workspaceSizes).toBeNull()
        expect(logic.values.inspectorWidth).toBeNull()
    })
})
