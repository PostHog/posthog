import { type TileCarry, carryTile } from './carryTile'

function renderGrid(): { grid: HTMLElement; body: HTMLElement } {
    document.body.innerHTML = `
        <div class="react-grid-layout">
            <div class="react-grid-item">
                <div class="body">chart</div>
            </div>
        </div>`
    return { grid: document.querySelector('.react-grid-layout')!, body: document.querySelector('.body')! }
}

function clickOn(target: Element): MouseEvent {
    const event = new MouseEvent('click', { bubbles: true, cancelable: true, clientX: 10, clientY: 10 })
    target.dispatchEvent(event)
    return event
}

describe('carryTile', () => {
    let listeners: AbortController
    let carries: TileCarry[]

    const listen = <K extends keyof DocumentEventMap>(
        target: EventTarget,
        type: K,
        handler: (event: DocumentEventMap[K]) => unknown
    ): void => target.addEventListener(type, handler as EventListener, { signal: listeners.signal })

    const startCarry = (props: Parameters<typeof carryTile>[0]): TileCarry => {
        const carry = carryTile(props)
        carries.push(carry)
        return carry
    }

    beforeEach(() => {
        jest.useFakeTimers()
        listeners = new AbortController()
        carries = []
    })

    afterEach(() => {
        carries.forEach((carry) => carry.cancel())
        listeners.abort()
        jest.runOnlyPendingTimers()
        jest.useRealTimers()
        document.body.innerHTML = ''
    })

    it('ends the drag on the first release, which reaches the grid, and swallows the click that follows it', () => {
        const { grid, body } = renderGrid()
        const releases: MouseEvent[] = []
        listen(document, 'mouseup', (event) => releases.push(event))
        const onDrop = jest.fn()

        startCarry({ grid, clientX: 10, clientY: 10, onDrop, onCancel: jest.fn() })
        body.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0, clientX: 11 }))
        const dropClick = clickOn(body)

        expect(releases).toHaveLength(1)
        expect(releases[0].defaultPrevented).toBe(false)
        expect(onDrop).toHaveBeenCalledTimes(1)
        expect(dropClick.defaultPrevented).toBe(true)

        jest.runAllTimers()
        expect(clickOn(body).defaultPrevented).toBe(false)
    })

    it('replays the last pointer position on scroll until the tile is dropped', () => {
        const { grid, body } = renderGrid()
        const moves: [number, number][] = []
        listen(document, 'mousemove', (event) => moves.push([event.clientX, event.clientY]))

        startCarry({ grid, clientX: 10, clientY: 10, onDrop: jest.fn(), onCancel: jest.fn() })
        body.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: 40, clientY: 60 }))
        body.dispatchEvent(new Event('scroll'))
        expect(moves).toEqual([
            [40, 60],
            [40, 60],
        ])

        body.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, button: 0 }))
        body.dispatchEvent(new Event('scroll'))
        expect(moves).toHaveLength(2)
    })

    it('puts the tile back on Esc by releasing at the pick-up point', () => {
        const { grid } = renderGrid()
        const pointer: [string, number, number][] = []
        const record = (event: MouseEvent): number => pointer.push([event.type, event.clientX, event.clientY])
        listen(document, 'mousemove', record)
        listen(document, 'mouseup', record)
        const onCancel = jest.fn()
        const onDrop = jest.fn()

        startCarry({ grid, clientX: 25, clientY: 40, onDrop, onCancel })
        window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))

        expect(onCancel).toHaveBeenCalledTimes(1)
        expect(onDrop).not.toHaveBeenCalled()
        expect(pointer).toEqual([
            ['mousemove', 25, 40],
            ['mouseup', 25, 40],
        ])
    })
})
