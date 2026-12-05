import { useValues } from 'kea'
import { combineUrl, router } from 'kea-router'

import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

import { isSelfDrivingSpacesEnabled } from '../../spaces/selfDrivingSpaces'
import { INBOX_TAB_LABEL } from '../types'

/**
 * A report's detail URL, with an optional `back` path for surfaces outside the inbox that embed
 * report cards (the detail header reads it to label its back button). The Reports list is one
 * column of sections, so back always lands where the card was.
 */
export function inboxReportDetailUrl(reportId: string, backUrl?: string): string {
    return backUrl
        ? combineUrl(urls.inboxReport('reports', reportId), { back: backUrl }).url
        : urls.inboxReport('reports', reportId)
}

/** The current inbox page as a `back` path: no project prefix, with its search params. */
export function inboxBackPath(location: { pathname: string; search: string }): string {
    return removeProjectIdIfPresent(location.pathname) + location.search
}

/**
 * Report detail URLs that return to the page the reader is on, for report links on inbox surfaces
 * other than the Reports list (a scout page with its pane and finding, findings, runs, scratchpad).
 */
export function useInboxReportDetailUrl(): (reportId: string) => string {
    const { location } = useValues(router)
    const backUrl = inboxBackPath(location)
    return (reportId) => inboxReportDetailUrl(reportId, backUrl)
}

function isSpacesBackLabelEnabled(): boolean {
    try {
        const mounted = featureFlagLogic.findMounted()
        return Boolean(
            mounted && mounted.values.receivedFeatureFlags && isSelfDrivingSpacesEnabled(mounted.values.featureFlags)
        )
    } catch {
        return false
    }
}

function spacesBackLabel(path: string, spacesEnabled?: boolean): string | null {
    const spacesBase = urls.inbox('spaces')
    const isSpacesList = path === spacesBase
    const isSpaceDetail = path.startsWith(`${spacesBase}/`)
    if (!isSpacesList && !isSpaceDetail) {
        return null
    }
    const showSpacesLabel = spacesEnabled ?? isSpacesBackLabelEnabled()
    if (!showSpacesLabel) {
        return 'Back'
    }
    return isSpacesList ? INBOX_TAB_LABEL.spaces : 'Space'
}

/** The report header's back button label for a `?back=` path, named for where it goes. */
export function inboxReportBackLabel(backUrl: string, spacesEnabled?: boolean): string {
    if (backUrl.startsWith(urls.inboxTriage())) {
        return 'Triage'
    }
    const path = backUrl.split(/[?#]/)[0]
    const spacesLabel = spacesBackLabel(path, spacesEnabled)
    if (spacesLabel !== null) {
        return spacesLabel
    }
    switch (path) {
        case urls.inbox('monitoring'):
            return INBOX_TAB_LABEL.monitoring
        case urls.inbox('scouts'):
            return INBOX_TAB_LABEL.scouts
        case urls.inboxFindings():
            return 'Findings'
        case urls.inboxRuns():
            return 'Runs'
        case urls.inboxScratchpad():
            return 'Scratchpad'
    }
    return path.startsWith(`${urls.inbox('scouts')}/`) ? 'Scout' : 'Back'
}

/**
 * Where an `/inbox/<tab>` segment from the old inbox layout lands, or null for a segment the inbox
 * serves itself. Slack notifications, bookmarks, and links from other products carry whichever
 * segments were live when they were written.
 *
 * The three old report lists (`pulls`, `archived`, `not-actionable`) are sections of one list, so
 * they all resolve to it.
 */
export function inboxTabRedirectPath(
    tab: string | undefined,
    searchParams: Record<string, unknown> = {},
    hashParams: Record<string, unknown> = {}
): string | null {
    // OAuth callbacks may still target the page where a source connection was started.
    if (searchParams.setup === 'signal-sources' && (tab === undefined || tab === 'config' || tab === 'settings')) {
        return urls.inbox('sources')
    }
    switch (tab) {
        case 'pulls':
        case 'archived':
        case 'not-actionable':
            return urls.inbox('reports')
        case 'runs':
            return urls.inboxRuns()
        case 'config':
        case 'settings':
            // Scout template links (`/inbox/config#createScout=`) open the create modal, which lives with the scouts.
            return hashParams.createScout ? urls.inbox('scouts') : urls.settings('environment-self-driving')
        default:
            return null
    }
}

/**
 * The hash to keep on a redirect from `inboxTabRedirectPath`. Bookmarks of the old settings tab
 * carry `#steering`, and the settings page names that setting `self-driving-steering`.
 */
export function inboxRedirectHashParams(
    redirectPath: string,
    hashParams: Record<string, unknown> = {}
): Record<string, unknown> {
    if (redirectPath !== urls.settings('environment-self-driving') || !('steering' in hashParams)) {
        return hashParams
    }
    const { steering, ...rest } = hashParams
    return { ...rest, 'self-driving-steering': steering }
}
