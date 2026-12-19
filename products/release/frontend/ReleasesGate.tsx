import { useValues } from 'kea'

import { IconFlag } from '@posthog/icons'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { SceneContent } from '~/layout/scenes/components/SceneContent'

import { releaseLogic } from './releaseLogic'

export function ReleasesGate({ children, area = false }: { children: JSX.Element; area?: boolean }): JSX.Element {
    const { releasesEnabled, releasesAreaEnabled } = useValues(releaseLogic)

    if (!(area ? releasesAreaEnabled : releasesEnabled)) {
        return (
            <SceneContent>
                <div data-quill>
                    <Empty>
                        <EmptyHeader>
                            <EmptyMedia variant="icon">
                                <IconFlag />
                            </EmptyMedia>
                            <EmptyTitle>Releases are not available</EmptyTitle>
                            <EmptyDescription>Releases are not enabled for your project.</EmptyDescription>
                        </EmptyHeader>
                    </Empty>
                </div>
            </SceneContent>
        )
    }
    return children
}
