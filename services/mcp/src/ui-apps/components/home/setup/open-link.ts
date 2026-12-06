import type { App } from '@modelcontextprotocol/ext-apps'

import { captureLinkOpened } from '../../../analytics/posthog'

export type OpenLink = (url: string) => Promise<boolean>

// A host can refuse to open a link, for example when the person cancels its confirmation, and the page then needs to
// know so it doesn't report a page that never opened.
export function hostLinkOpener(app: Pick<App, 'openLink'> | null, openInBrowser: (url: string) => void): OpenLink {
    return async (url) => {
        if (!app) {
            openInBrowser(url)
            return true
        }
        captureLinkOpened(url)
        try {
            const result = await app.openLink({ url })
            return !result.isError
        } catch {
            return false
        }
    }
}
