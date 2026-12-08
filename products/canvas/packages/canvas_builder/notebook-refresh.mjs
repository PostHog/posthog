export function installNotebookRefresh(port, stateSet) {
    const listeners = new Set()
    let state, toolbar, checkbox, action, progress, status, delay

    const refresh = () => stateSet('__posthog_notebook_refresh__:apply', true, { scope: 'user' })
    const setAutoRefresh = (auto) => stateSet('__posthog_notebook_refresh__:auto', auto, { scope: 'user' })

    function showCommandError() {
        if (status) {
            status.textContent = "Couldn't update app data. Try again."
        }
    }

    function createToolbar() {
        toolbar = document.createElement('div')
        toolbar.setAttribute('role', 'group')
        toolbar.setAttribute('aria-label', 'Data updates')
        toolbar.style.cssText =
            'position:sticky;bottom:0;z-index:5;display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:.65rem;min-height:2.5rem;padding:.25rem .75rem;box-sizing:border-box;background:Canvas;color:CanvasText;border-top:1px solid color-mix(in srgb,CanvasText 15%,transparent);font:13px system-ui'
        status = document.createElement('span')
        status.setAttribute('role', 'status')
        progress = document.createElement('progress')
        progress.setAttribute('aria-label', 'Updating results')
        progress.style.cssText = 'appearance:auto;width:2.5rem;height:.5rem'
        progress.hidden = true
        const label = document.createElement('label')
        label.style.cssText = 'display:inline-flex;align-items:center;gap:.35rem;white-space:nowrap;cursor:pointer'
        checkbox = document.createElement('input')
        checkbox.type = 'checkbox'
        checkbox.addEventListener('change', () => setAutoRefresh(checkbox.checked).catch(showCommandError))
        label.append(checkbox, 'Auto-update')
        action = document.createElement('button')
        action.type = 'button'
        action.style.cssText =
            'font:inherit;min-width:6.5rem;padding:.3rem .6rem;border:1px solid GrayText;border-radius:.375rem;background:ButtonFace;color:ButtonText;cursor:pointer'
        action.addEventListener('click', () => refresh().catch(showCommandError))
        toolbar.append(status, progress, label, action)
        document.body.append(toolbar)
    }

    function render() {
        if (!state || !document.body || listeners.size) {
            toolbar?.remove()
            toolbar = undefined
            clearTimeout(delay)
            delay = undefined
            return
        }
        if (!toolbar) {
            createToolbar()
        }
        checkbox.checked = state.auto
        action.disabled = state.busy
        action.textContent = state.failed ? 'Retry' : !state.auto && state.dirty ? 'Apply changes' : 'Refresh'
        if (!state.busy) {
            clearTimeout(delay)
            delay = undefined
            progress.hidden = true
            status.textContent = state.failed ? "Couldn't update app data." : ''
        } else if (delay === undefined) {
            status.textContent = ''
            delay = setTimeout(() => {
                status.textContent = 'Updating results…'
                progress.hidden = false
            }, 1000)
        }
    }

    port.addEventListener('message', ({ data }) => {
        if (data?.channel === 'posthog-canvas' && data.type === 'notebook-update' && data.refreshState) {
            state = Object.freeze({ ...data.refreshState })
            render()
            listeners.forEach((listener) => listener(state))
        }
    })
    document.addEventListener('DOMContentLoaded', render, { once: true })
    Object.defineProperties(ph, {
        refresh: { value: refresh },
        setAutoRefresh: { value: setAutoRefresh },
        watchRefresh: {
            value(listener) {
                listeners.add(listener)
                render()
                if (state) {
                    listener(state)
                }
                return () => {
                    listeners.delete(listener)
                    render()
                }
            },
        },
    })
}
