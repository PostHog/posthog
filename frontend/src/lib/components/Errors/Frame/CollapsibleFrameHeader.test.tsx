import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { BindLogic } from 'kea'
import { useState } from 'react'

import { initKeaTests } from '~/test/init'

import { errorPropertiesLogic } from '../errorPropertiesLogic'
import { ErrorTrackingStackFrame, ErrorTrackingStackFrameRecord } from '../types'
import { CollapsibleFrame } from './CollapsibleFrame'

const frame: ErrorTrackingStackFrame = {
    raw_id: 'frame-1',
    mangled_name: 'handle_request',
    line: 42,
    column: 3,
    source: 'src/app/main.py',
    in_app: true,
    resolved_name: 'handle_request',
    lang: 'python',
    resolved: true,
    resolve_failure: null,
    module: null,
}

const record = {
    raw_id: 'frame-1',
    context: { before: [], line: { number: 42, line: 'raise ValueError()' }, after: [] },
} as unknown as ErrorTrackingStackFrameRecord

function Frame(): JSX.Element {
    const [expanded, setExpanded] = useState(false)
    return (
        <BindLogic logic={errorPropertiesLogic} props={{ properties: {}, id: 'test' }}>
            <CollapsibleFrame
                frame={frame}
                record={record}
                recordLoading={false}
                expanded={expanded}
                onExpandedChange={setExpanded}
            />
        </BindLogic>
    )
}

function renderHeader(): HTMLElement {
    render(<Frame />)
    return screen.getByText('handle_request').closest('[aria-expanded]') as HTMLElement
}

function selectText(text: string): void {
    jest.spyOn(window, 'getSelection').mockReturnValue({ toString: () => text } as Selection)
}

describe('CollapsibleFrameHeader', () => {
    beforeEach(() => {
        initKeaTests()
        // Base UI dispatches the click for Enter as a PointerEvent, which jsdom lacks
        window.PointerEvent ??= window.MouseEvent as unknown as typeof PointerEvent
    })

    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    it('keeps the frame text out of a button, where browsers block selecting it', () => {
        const header = renderHeader()

        expect(header.tagName).toBe('DIV')
        expect(screen.getByText('src/app/main.py@42:3').closest('button')).toBeNull()
    })

    it.each([
        {
            action: 'a click',
            selected: '',
            press: (el: HTMLElement) => fireEvent.click(el, { detail: 1 }),
            expanded: 'true',
        },
        {
            action: 'a click that ends a text selection',
            selected: 'handle_request',
            press: (el: HTMLElement) => fireEvent.click(el, { detail: 1 }),
            expanded: 'false',
        },
        {
            action: 'Enter while text is selected',
            selected: 'handle_request',
            press: (el: HTMLElement) => fireEvent.keyDown(el, { key: 'Enter' }),
            expanded: 'true',
        },
    ])('$action leaves aria-expanded $expanded', ({ selected, press, expanded }) => {
        const header = renderHeader()
        selectText(selected)

        press(header)

        expect(header).toHaveAttribute('aria-expanded', expanded)
    })
})
