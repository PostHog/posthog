import { useValues } from 'kea'

import { IconFolderOpen } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spacesListLogic } from '../spacesListLogic'
import { inboxSpaceUrl } from '../spaceUrls'

export interface ScoutSpaceNoteProps {
    spaceId: string | null | undefined
}

function ResolvedScoutSpaceNote({ spaceId }: { spaceId: string }): JSX.Element | null {
    const { spaces } = useValues(spacesListLogic)
    const space = spaces.find((candidate) => candidate.id === spaceId) ?? null

    if (!space) {
        return null
    }

    return (
        <div className="flex min-w-0 max-w-full items-center gap-1.5" data-quill data-attr="scout-detail-space-note">
            <IconFolderOpen className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
            <Text size="xs" variant="muted" render={<span />} className="flex min-w-0 flex-1 items-baseline gap-1">
                <span className="shrink-0">Runs in</span>
                <Button
                    variant="link"
                    size="inline"
                    nativeButton={false}
                    className="min-w-0 max-w-full shrink"
                    render={<LinkPrimitive to={inboxSpaceUrl(space.id)} title={space.name} />}
                    data-attr="scout-detail-space-link"
                >
                    <span className="min-w-0 truncate">{space.name}</span>
                </Button>
            </Text>
        </div>
    )
}

export function ScoutSpaceNote({ spaceId }: ScoutSpaceNoteProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled || !spaceId) {
        return null
    }
    return <ResolvedScoutSpaceNote spaceId={spaceId} />
}
