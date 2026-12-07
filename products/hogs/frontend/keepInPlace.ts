const spacers = new WeakMap<HTMLElement, { extra: number }>()

function scrollParent(element: HTMLElement): HTMLElement | null {
    for (let node = element.parentElement; node; node = node.parentElement) {
        if (/(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight) {
            return node
        }
    }
    return document.scrollingElement instanceof HTMLElement ? document.scrollingElement : null
}

function addSpace(scroller: HTMLElement, content: HTMLElement, extra: number): void {
    const held = spacers.get(content)
    const state = held ?? { extra: 0 }
    state.extra += extra
    spacers.set(content, state)
    content.style.marginBottom = `${state.extra}px`
    if (held) {
        return
    }
    const release = (): void => {
        if (scroller.scrollTop + scroller.clientHeight > scroller.scrollHeight - state.extra - 1) {
            return
        }
        spacers.delete(content)
        content.style.marginBottom = ''
        scroller.removeEventListener('scroll', release)
    }
    scroller.addEventListener('scroll', release, { passive: true })
}

export function keepInPlace(element: HTMLElement | null, top: number | undefined): void {
    if (!element || top === undefined) {
        return
    }
    const scroller = scrollParent(element)
    const drift = element.getBoundingClientRect().top - top
    if (!scroller || Math.abs(drift) < 0.5) {
        return
    }
    const room = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop
    const content = scroller.firstElementChild
    if (drift > room && content instanceof HTMLElement) {
        addSpace(scroller, content, Math.ceil(drift - room))
    }
    scroller.scrollTop += drift
}

const places = new Map<string, { top: number; at: number }>()

export function rememberPlace(key: string, element: Element | null | undefined): void {
    if (element) {
        places.set(key, { top: element.getBoundingClientRect().top, at: performance.now() })
    }
}

export function takePlace(key: string, element: HTMLElement | null | undefined): void {
    const place = places.get(key)
    places.delete(key)
    if (place && element && performance.now() - place.at < 2000) {
        keepInPlace(element, place.top)
    }
}
