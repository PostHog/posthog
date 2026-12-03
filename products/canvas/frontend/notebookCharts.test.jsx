import { act, cleanup, render, screen } from '@testing-library/react'
import React, { useLayoutEffect } from 'react'

import { installNotebookCharts } from '../packages/canvas_builder/notebook-charts.mjs'

afterEach(() => {
    cleanup()
    delete globalThis.ph
})

it('shows appearance received between rendering and subscribing, and hides editing for viewers', () => {
    const port = new EventTarget()
    globalThis.ph = {}
    installNotebookCharts(port, async () => {})
    const { Metric } = ph.notebookComponents(React)
    const update = (editable) =>
        port.dispatchEvent(
            new MessageEvent('message', {
                data: {
                    channel: 'posthog-canvas',
                    type: 'notebook-update',
                    chartAppearance: {
                        editable,
                        settings: [{ id: 'activation', title: 'Activated accounts', number_format: 'percent' }],
                    },
                },
            })
        )
    function App() {
        useLayoutEffect(() => {
            update(true)
        }, [])
        return <Metric id="activation" title="Activation" value={0.42} />
    }
    render(<App />)
    expect(screen.getByRole('heading', { name: 'Activated accounts' })).toBeVisible()
    expect(screen.getByText('42%')).toBeVisible()
    expect(screen.getByLabelText('Edit appearance')).toBeVisible()
    act(() => update(false))
    expect(screen.queryByLabelText('Edit appearance')).toBeNull()
    expect(screen.getByText('42%')).toBeVisible()
})
import '@testing-library/jest-dom'
