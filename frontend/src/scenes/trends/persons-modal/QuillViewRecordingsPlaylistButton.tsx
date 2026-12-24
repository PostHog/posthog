import { ReactNode } from 'react'

import { IconArrowUpRight } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'

import { RecordingUniversalFilters, ReplayTabs } from '~/types'

interface QuillViewRecordingsPlaylistButtonProps {
    filters: Partial<RecordingUniversalFilters>
    tooltip?: ReactNode
}

export function QuillViewRecordingsPlaylistButton({
    filters,
    tooltip,
}: QuillViewRecordingsPlaylistButtonProps): JSX.Element {
    return (
        <Button
            variant="outline"
            tooltip={tooltip}
            onClick={() => newInternalTab(urls.replay(ReplayTabs.Home, filters))}
        >
            View recordings
            <IconArrowUpRight />
        </Button>
    )
}
