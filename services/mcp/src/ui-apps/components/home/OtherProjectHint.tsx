import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
} from '@posthog/quill'

import type { HomeProjectRef } from '../../apps/home-data'

export type OtherProjectLoad = 'idle' | 'loading' | 'failed'

function hintText(project: HomeProjectRef, load: OtherProjectLoad, canShow: boolean): string {
    if (load === 'failed') {
        return canShow ? `Couldn't open ${project.name}. Try again.` : `Couldn't open ${project.name}.`
    }
    return canShow
        ? 'It is another project in this organization.'
        : 'It is another project in this organization. Open PostHog to see it.'
}

export function OtherProjectHint({
    project,
    load,
    onShow,
}: {
    project: HomeProjectRef
    load: OtherProjectLoad
    onShow: (() => void) | null
}): JSX.Element {
    return (
        <Callout tone="info">
            <CalloutIcon />
            <CalloutContent>
                <CalloutTitle>{project.name} has events</CalloutTitle>
                <CalloutDescription>{hintText(project, load, onShow !== null)}</CalloutDescription>
            </CalloutContent>
            {onShow ? (
                <CalloutActions>
                    <Button variant="outline" size="sm" loading={load === 'loading'} onClick={onShow}>
                        Show it here
                    </Button>
                </CalloutActions>
            ) : null}
        </Callout>
    )
}
