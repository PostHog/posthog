import { renderHook } from '@testing-library/react'

import { useCarryTile } from './useCarryTile'

describe('useCarryTile', () => {
    let container: HTMLElement
    let gridItem: HTMLElement
    let handle: HTMLElement
    let resizeHandle: HTMLElement

    beforeEach(() => {
        jest.useFakeTimers()
        document.body.innerHTML = `
            <div class="container">
                <div class="react-grid-layout">
                    <div class="react-grid-item">
                        <div class="CardMeta"><span class="title">Signups</span></div>
                        <span class="react-resizable-handle react-resizable-handle-se"></span>
                    </div>
                </div>
            </div>`
        container = document.querySelector('.container')!
        gridItem = document.querySelector('.react-grid-item')!
        handle = document.querySelector('.title')!
        resizeHandle = document.querySelector('.react-resizable-handle')!
    })

    afterEach(() => {
        jest.runOnlyPendingTimers()
        jest.useRealTimers()
        document.body.innerHTML = ''
    })

    const renderMove = (
        enabled = true,
        gesture: 'move' | 'resize' = 'move'
    ): {
        onCarryCanceled: jest.Mock
        rerender: (enabled: boolean) => void
        result: { current: ReturnType<typeof useCarryTile> }
    } => {
        const onCarryCanceled = jest.fn()
        const props = (isEnabled: boolean): Parameters<typeof useCarryTile>[0] => ({
            containerRef: { current: container },
            enabled: isEnabled,
            onCarryCanceled,
        })
        const { result, rerender } = renderHook((isEnabled: boolean) => useCarryTile(props(isEnabled)), {
            initialProps: enabled,
        })
        if (gesture === 'move') {
            // react-grid-layout reports a drag start on the first pointer move, not on the press.
            document.addEventListener('mousemove', () => result.current.carryHeld(gridItem, 'move'), { once: true })
        } else {
            // react-resizable reports a resize start on the press itself.
            resizeHandle.addEventListener('mousedown', () => result.current.carryHeld(resizeHandle, 'resize'), {
                once: true,
            })
        }
        return { onCarryCanceled, rerender, result }
    }

    it.each([
        { kind: 'move' as const, pressOn: (): HTMLElement => handle },
        { kind: 'resize' as const, pressOn: (): HTMLElement => resizeHandle },
    ])('ends a dragged $kind when the button is released', ({ kind, pressOn }) => {
        const { result } = renderMove(true, kind)
        const gridReleases: MouseEvent[] = []
        document.addEventListener('mouseup', (event) => gridReleases.push(event))

        pressOn().dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))
        document.body.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: 60, clientY: 10 }))
        document.body.dispatchEvent(
            new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0, clientX: 60, clientY: 10 })
        )

        expect(gridReleases).toHaveLength(1)
        expect(gridReleases[0].defaultPrevented).toBe(false)
        expect(result.current.tileCarryInputRef.current).toBe('drag')
    })

    it('ends a resize on the release of an unmoved press on its handle', () => {
        const { result } = renderMove(true, 'resize')
        const gridReleases: MouseEvent[] = []
        document.addEventListener('mouseup', (event) => gridReleases.push(event))

        resizeHandle.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))
        document.body.dispatchEvent(
            new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0, clientX: 10, clientY: 10 })
        )

        expect(gridReleases).toHaveLength(1)
        expect(gridReleases[0].defaultPrevented).toBe(false)
        expect(result.current.tileCarryInputRef.current).toBe('drag')
    })

    it('does not pick a tile up when its title is clicked', () => {
        renderMove()
        const init = { bubbles: true, cancelable: true, clientX: 10, clientY: 10 }
        const press = new MouseEvent('mousedown', { ...init, button: 0 })
        const release = new MouseEvent('mouseup', { ...init, button: 0 })
        const click = new MouseEvent('click', init)

        handle.dispatchEvent(press)
        handle.dispatchEvent(release)
        handle.dispatchEvent(click)

        expect(press.defaultPrevented).toBe(false)
        expect(release.defaultPrevented).toBe(false)
        expect(click.defaultPrevented).toBe(false)
    })

    it.each([
        { kind: 'move' as const, target: (): HTMLElement => gridItem },
        { kind: 'resize' as const, target: (): HTMLElement => resizeHandle },
    ])('does not carry a $kind started by touch after an earlier mouse press', ({ kind, target }) => {
        const { onCarryCanceled, result } = renderMove(true, kind)
        handle.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))
        handle.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))

        target().dispatchEvent(new Event('touchstart', { bubbles: true }))
        result.current.carryHeld(target(), kind)
        target().dispatchEvent(new Event('touchend', { bubbles: true }))
        document.body.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Escape' }))

        expect(onCarryCanceled).not.toHaveBeenCalled()
    })

    it('puts a resize back to where it started on Escape', () => {
        const { onCarryCanceled, result } = renderMove(true, 'resize')
        const atRelease: [string, unknown[][]][] = []
        document.addEventListener('mouseup', () =>
            atRelease.push([result.current.tileCarryInputRef.current, [...onCarryCanceled.mock.calls]])
        )

        resizeHandle.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))
        document.body.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Escape' }))

        // The grid settles the resize on this release, so it must already know the resize was canceled.
        expect(atRelease).toEqual([['canceled', [['resize']]]])
    })

    it('puts a held tile back when edit mode ends', () => {
        const { onCarryCanceled, rerender } = renderMove(true, 'resize')
        resizeHandle.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0, clientX: 10, clientY: 10 }))

        rerender(false)

        expect(onCarryCanceled).toHaveBeenCalledWith('resize')
    })
})
