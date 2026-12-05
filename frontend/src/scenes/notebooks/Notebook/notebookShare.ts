import posthog from 'posthog-js'

import { urls } from 'scenes/urls'

export const getNotebookShareUrl = (shortId: string): string =>
    urls.absolute(urls.currentProject(urls.notebook(shortId)))

export const trackNotebookSharingInterest = (notebookUrl: string): void => {
    posthog.capture('pressed interested in notebook sharing', { url: notebookUrl })
}
