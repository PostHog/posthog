const INTERACTIVE = 'a,button,input,textarea,select,[role="button"],[role="combobox"],.LemonInput,.click-outside-block'

/**
 * A full-row click follows the row's own link. A plain click opens the drawer through the link's handler,
 * and Cmd, Ctrl, Shift or a middle click opens the full page in a new tab. Wire it to `onClick` and `onAuxClick`.
 */
export function clickRowLink(event: React.MouseEvent<HTMLElement>): void {
    const target = event.target as HTMLElement
    if (target.closest(INTERACTIVE)) {
        return
    }
    const link = event.currentTarget.querySelector<HTMLAnchorElement>('a[data-row-link]')
    if (!link) {
        return
    }
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.button === 1) {
        window.open(link.href, '_blank', 'noopener,noreferrer')
        return
    }
    if (event.button === 0) {
        link.click()
    }
}
