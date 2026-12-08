// The page loads main.js as a classic script, and document.currentScript is null once that script returns,
// so the URL is read while main.js runs.
const appScriptUrl =
    typeof document !== 'undefined' && document.currentScript instanceof HTMLScriptElement
        ? document.currentScript.src
        : null

const loads = new Map<string, Promise<unknown>>()

export function lazyEntryGlobal(entry: string): string {
    return `PostHogUiAppEntry_${entry.replace(/\W/g, '_')}`
}

export function canLoadLazyEntries(): boolean {
    return appScriptUrl !== null
}

export function loadLazyEntry<T>(entry: string): Promise<T> {
    const loading = loads.get(entry) ?? injectEntryScript(entry)
    loads.set(entry, loading)
    loading.catch(() => loads.delete(entry))
    return loading as Promise<T>
}

function injectEntryScript(entry: string): Promise<unknown> {
    if (!appScriptUrl) {
        return Promise.reject(new Error('The app script URL is unknown'))
    }
    const script = document.createElement('script')
    script.src = new URL(`${entry}.js`, appScriptUrl).href
    return new Promise((resolve, reject) => {
        script.onload = () => {
            const exports = (window as unknown as Record<string, unknown>)[lazyEntryGlobal(entry)]
            if (exports) {
                resolve(exports)
            } else {
                reject(new Error(`${entry}.js did not define its exports`))
            }
        }
        script.onerror = () => {
            script.remove()
            reject(new Error(`Couldn't load ${entry}.js`))
        }
        document.head.appendChild(script)
    })
}
