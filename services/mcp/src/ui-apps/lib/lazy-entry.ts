// document.currentScript is null once main.js returns, so the URL is read while main.js runs.
const appScriptUrl =
    typeof document !== 'undefined' && document.currentScript instanceof HTMLScriptElement
        ? document.currentScript.src || null
        : null

const loads = new Map<string, Promise<unknown>>()

class LazyEntryError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'LazyEntryError'
    }
}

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
        return Promise.reject(new LazyEntryError('The app script URL is unknown'))
    }
    const script = document.createElement('script')
    script.src = new URL(`${entry}.js`, appScriptUrl).href
    return new Promise((resolve, reject) => {
        script.onload = () => {
            const exports = (window as unknown as Record<string, unknown>)[lazyEntryGlobal(entry)]
            if (exports) {
                resolve(exports)
            } else {
                reject(new LazyEntryError(`${entry}.js did not define its exports`))
            }
        }
        script.onerror = () => {
            script.remove()
            reject(new LazyEntryError(`Couldn't load ${entry}.js`))
        }
        document.head.appendChild(script)
    })
}
