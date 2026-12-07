export type ReplayLayout = 'classic' | 'compact' | 'youtube'

export const STAFF_REPLAY_LAYOUTS: ReplayLayout[] = ['classic', 'compact', 'youtube']

export function replayLayoutFrom(
    preferClassicLayout: boolean,
    staffOverride: ReplayLayout | null = null
): ReplayLayout {
    return staffOverride ?? (preferClassicLayout ? 'classic' : 'compact')
}

export function staffReplayLayout(storedOverride: ReplayLayout | null): ReplayLayout {
    return storedOverride && STAFF_REPLAY_LAYOUTS.includes(storedOverride) ? storedOverride : 'compact'
}

export function isNewReplayLayout(layout: ReplayLayout): boolean {
    return layout !== 'classic'
}

/** The watch layout only shapes players whose host opted in, which is the replay playlist. */
export function playerUsesWatchLayout(layout: ReplayLayout, logicProps: { watchLayout?: boolean }): boolean {
    return isNewReplayLayout(layout) && !!logicProps.watchLayout
}

export function isFeedReplayLayout(layout: ReplayLayout): boolean {
    return layout === 'youtube'
}
